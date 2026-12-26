"""Durable cron jobs (Stage 5).

Jobs are data, stored as JSON in the profile cron directory
(<profile-home>/cron/jobs.json), with an append-only run history
(<profile-home>/cron/history.jsonl) and delivery files under
<profile-home>/cron/deliveries/. A job carries its profile
explicitly, so a tick always knows whose home, memory, skills, and
permissions it runs under.

Schedule expressions are the classic five fields: minute, hour,
day of month, month, day of week. Each field supports *, */step,
single values, ranges (a-b), stepped ranges (a-b/step), and comma
lists of those. Day of week is 0-7 with both 0 and 7 meaning
Sunday. When both day-of-month and day-of-week are restricted,
standard cron semantics apply: a day matches when either field
matches. Times are local time, like system cron. No seconds field
and no names inside the five fields; anything outside the subset
is a clear error, never a guess.

Job creation also accepts a deterministic natural-language subset
(Stage 34, parse_natural_schedule): "every 15 minutes", "hourly",
"every weekday at 9am", "mondays and fridays at 9:30 pm",
"monthly on the 1st at 09:00", and the @daily/@hourly/@weekly/
@monthly/@midnight aliases. It is a fixed grammar, not a model
call: anything outside it (vague wording, one-shot dates like
"tomorrow") is rejected with examples. The canonical five-field
expression is what gets stored in "schedule"; the original words
are kept in "schedule_text". CronSchedule itself stays strict
five-field, so the stored form is always the invariant.

Unattended policy is the point. A cron run has no human at a
terminal, so there is no approval callback and anything that would
need exact approval is denied and recorded in the run history.
Narrow allow rules stored on the job can pre-authorize specific
actions (the same permission-rule syntax as settings); deny rules
on the job and the hard floor (git push and friends) still win.
Learning never grants authority, and neither does a schedule.

Overlap and missed runs are explicit per job:
  overlap skip   a tick that finds the job already running records
                 a skipped run and moves on (default)
  overlap queue  the due run is queued and executes right after
                 the current one finishes, once
  missed skip    fires missed while no supervisor ran are dropped
                 (default); only the next future fire counts
  missed run_once  one catch-up run executes for all missed fires

Every scheduled fire has an idempotency key (job id plus scheduled
minute). A tick that repeats, a daemon restarted mid-minute, or a
system cron overlap cannot execute the same fire twice: the key is
claimed in the history before the run starts.

Per-job jitter (Stage 49): jitter_seconds (0-3600, default 0)
delays each fire by a deterministic offset in [0, jitter_seconds],
hashed from the job id and scheduled minute, so many jobs sharing
a minute spread out instead of stampeding, and the same fire
always gets the same offset across ticks and restarts. Jitter
only ever delays, never advances, a fire. Missed/overlap
determination is unchanged: missed is judged when the fire is
first seen due, overlap when it actually runs. A due fire whose
effective time (scheduled minute plus offset) is still ahead is
recorded in the job's persisted pending_fires list, so advancing
last_tick_at cannot lose it; the first tick at or after the
effective time runs it exactly once (the idempotency key still
guards duplicates) and clears it. A pending fire whose minute no
longer matches an edited schedule is dropped, and a disabled job's
pending fires simply wait: disabling pauses them, re-enabling
lets a still-valid pending fire run. The daemon tick interval is
the granularity floor: an offset of 30s with a 60s tick still
starts on a tick boundary, never mid-interval.

Supervision has two shapes: `styx cron daemon` (foreground loop
with a lock file and heartbeat) and `styx cron tick` (one shot,
for system cron or a systemd timer). Both call the same tick.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from styx_harness.jsonfile import atomic_write_json, load_json
from styx_harness.procutil import pid_alive

JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
OVERLAP_POLICIES = ("skip", "queue")
MISSED_POLICIES = ("skip", "run_once")
DELIVERY_TARGETS = ("file", "log", "gateway", "none")
MAX_JITTER_SECONDS = 3600


def _now_iso(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: str):
    try:
        return datetime.strptime(
            str(text), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# -- schedule parser ----------------------------------------------------

_FIELD_BOUNDS = ((0, 59, "minute"), (0, 23, "hour"),
                 (1, 31, "day of month"), (1, 12, "month"),
                 (0, 7, "day of week"))


class CronSchedule:
    """A parsed five-field cron expression."""

    def __init__(self, expression: str):
        self.expression = " ".join(str(expression or "").split())
        fields = self.expression.split(" ")
        if len(fields) != 5:
            raise ValueError(
                "cron schedule needs exactly 5 fields (minute hour "
                "day-of-month month day-of-week), got %d in %r"
                % (len(fields), expression))
        self.sets: list[set] = []
        self.restricted: list[bool] = []
        for raw, (low, high, label) in zip(fields, _FIELD_BOUNDS):
            values = self._parse_field(raw, low, high, label)
            if label == "day of week" and 7 in values:
                values.discard(7)
                values.add(0)
            self.sets.append(values)
            self.restricted.append(raw != "*")

    @staticmethod
    def _parse_field(raw: str, low: int, high: int,
                     label: str) -> set:
        values: set = set()
        for part in raw.split(","):
            part = part.strip()
            if not part:
                raise ValueError(
                    "empty item in %s field %r" % (label, raw))
            step = 1
            base = part
            if "/" in part:
                base, _, step_text = part.partition("/")
                try:
                    step = int(step_text)
                except ValueError:
                    raise ValueError(
                        "invalid step in %s field %r" % (label, part))
                if step < 1:
                    raise ValueError(
                        "step must be at least 1 in %s field %r"
                        % (label, part))
            if base == "*":
                start, end = low, high
            elif "-" in base:
                start_text, _, end_text = base.partition("-")
                try:
                    start, end = int(start_text), int(end_text)
                except ValueError:
                    raise ValueError(
                        "invalid range in %s field %r" % (label, part))
            else:
                try:
                    start = end = int(base)
                except ValueError:
                    raise ValueError(
                        "invalid value in %s field %r: numbers, *, "
                        "ranges, steps, and lists only (no names)"
                        % (label, part))
                if step != 1:
                    end = high
            if start < low or end > high or start > end:
                raise ValueError(
                    "%s value out of range in %r: allowed %d-%d"
                    % (label, part, low, high))
            values.update(range(start, end + 1, step))
        if not values:
            raise ValueError("%s field %r matches nothing"
                             % (label, raw))
        return values

    def matches(self, moment: datetime) -> bool:
        minute, hour, dom, month, dow = self.sets
        if moment.minute not in minute or moment.hour not in hour:
            return False
        if moment.month not in month:
            return False
        # Python weekday(): Monday 0. Cron: Sunday 0.
        cron_dow = (moment.weekday() + 1) % 7
        dom_match = moment.day in dom
        dow_match = cron_dow in dow
        dom_restricted = self.restricted[2]
        dow_restricted = self.restricted[4]
        if dom_restricted and dow_restricted:
            return dom_match or dow_match
        if dom_restricted:
            return dom_match
        if dow_restricted:
            return dow_match
        return True

    def next_fire(self, after: datetime) -> datetime:
        """First matching minute strictly after `after` (local)."""
        candidate = after.replace(second=0, microsecond=0) \
            + timedelta(minutes=1)
        # Five years of minutes bounds the search; a schedule like
        # Feb 29 still resolves, an impossible one errors clearly.
        for _ in range(60 * 24 * 366 * 5):
            if self.matches(candidate):
                return candidate
            candidate += timedelta(minutes=1)
        raise ValueError(
            "schedule %r has no fire time in the next five years"
            % self.expression)

    def fires_between(self, start: datetime,
                      end: datetime) -> list[datetime]:
        """Matching minutes in (start, end], oldest first."""
        fires = []
        cursor = start
        while True:
            nxt = self.next_fire(cursor)
            if nxt > end:
                return fires
            fires.append(nxt)
            cursor = nxt
            if len(fires) > 10000:
                return fires


# -- natural-language schedules (Stage 34) --------------------------------
#
# A deterministic grammar, stdlib only, no model call. Supported:
#   every minute | every N minutes        (N 1-59)
#   hourly | every hour | every N hours   (N 1-23, on the hour)
#   daily | every day [at TIME]           (no time means midnight)
#   weekdays | every weekday [at TIME]    (Mon-Fri)
#   weekends | every weekend [at TIME]    (Sat+Sun)
#   [every] DAY[,DAY| and DAY...] [at TIME]
#       full or 3-letter day names, singular or plural
#   weekly [on DAYS] [at TIME]            (bare weekly = Sunday)
#   monthly [on the Dth | on day D] [at TIME]     (D 1-31, default 1)
#   every month on the Dth [at TIME]
#   on day D of every month [at TIME]
#   @daily @midnight @hourly @weekly @monthly @yearly @annually
# TIME is local time: 24-hour HH:MM, 12-hour with am/pm ("9am",
# "9:30 pm"), "noon", "midnight", or a bare hour ("at 9" means
# 09:00, documented rather than guessed silently). Anything else,
# including vague wording and one-shot dates, raises ValueError
# with examples. A monthly day past a short month's end simply
# does not fire that month (standard cron day-of-month semantics).

_NATURAL_EXAMPLES = (
    'examples: "every 15 minutes", "hourly", "every day at 9am", '
    '"weekdays at 09:00", "mondays and fridays at 9:30 pm", '
    '"monthly on the 1st at 9", "@daily", or a five-field cron '
    'expression like "0 9 * * 1-5"')

_NATURAL_ALIASES = {
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}

_DAY_NAMES = {
    "sun": 0, "sunday": 0, "sundays": 0,
    "mon": 1, "monday": 1, "mondays": 1,
    "tue": 2, "tues": 2, "tuesday": 2, "tuesdays": 2,
    "wed": 3, "weds": 3, "wednesday": 3, "wednesdays": 3,
    "thu": 4, "thur": 4, "thurs": 4, "thursday": 4, "thursdays": 4,
    "fri": 5, "friday": 5, "fridays": 5,
    "sat": 6, "saturday": 6, "saturdays": 6,
}

_TIME_RE = re.compile(
    r"^(noon|midnight|(\d{1,2})(?::(\d{2}))?"
    r"\s*(am|pm|a\.m\.?|p\.m\.?)?)$")


def _natural_error(text: str, reason: str = "") -> ValueError:
    message = "unsupported schedule %r" % text
    if reason:
        message += ": " + reason
    return ValueError(message + "; " + _NATURAL_EXAMPLES)


def _parse_time_of_day(text: str, whole: str) -> tuple:
    match = _TIME_RE.match(text.strip())
    if not match:
        raise _natural_error(
            whole, "invalid time %r (use HH:MM, 9am, 9:30 pm, "
            "noon, or midnight)" % text.strip())
    if match.group(1) == "noon":
        return (12, 0)
    if match.group(1) == "midnight":
        return (0, 0)
    hour = int(match.group(2))
    minute = int(match.group(3) or 0)
    meridiem = (match.group(4) or "").replace(".", "")
    if minute > 59:
        raise _natural_error(
            whole, "invalid time %r: minute must be 0-59"
            % text.strip())
    if meridiem:
        if not 1 <= hour <= 12:
            raise _natural_error(
                whole, "invalid time %r: hour with am/pm must be "
                "1-12" % text.strip())
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    elif hour > 23:
        raise _natural_error(
            whole, "invalid time %r: hour must be 0-23"
            % text.strip())
    return (hour, minute)


def _parse_day_list(text: str):
    """Cron day-of-week numbers for 'mon,wed and fridays', or None."""
    parts = [part.strip() for part in
             re.split(r",|\band\b|&", text) if part.strip()]
    if not parts:
        return None
    days = []
    for part in parts:
        if part not in _DAY_NAMES:
            return None
        days.append(_DAY_NAMES[part])
    return sorted(set(days))


def parse_natural_schedule(text: str) -> str:
    """Canonical five-field cron for a natural-language schedule.

    Raises ValueError with examples for anything outside the
    supported deterministic subset; never guesses.
    """
    original = str(text or "").strip()
    normalized = " ".join(original.lower().split()).rstrip(".")
    if not normalized:
        raise _natural_error(original, "schedule is empty")
    if normalized in _NATURAL_ALIASES:
        return _NATURAL_ALIASES[normalized]
    if re.search(r"\b(tomorrow|today|tonight|once)\b"
                 r"|^next\b|\bin \d+ (minute|hour|day)", normalized):
        raise _natural_error(
            original, "one-shot dates are not a recurring cron "
            "schedule")
    if re.search(r"\b(sometimes|occasionally|whenever)\b"
                 r"|now and then|every other", normalized):
        raise _natural_error(
            original, "vague or alternating schedules cannot be "
            "expressed as cron")

    def at_time(rest):
        if not rest:
            return (0, 0)
        return _parse_time_of_day(rest, original)

    match = re.match(r"^every (\d+) ?(minutes?|mins?)$", normalized)
    if match or normalized == "every minute":
        count = int(match.group(1)) if match else 1
        if not 1 <= count <= 59:
            raise _natural_error(
                original, "every N minutes needs N between 1 and "
                "59 (use \"hourly\" for 60)")
        return "* * * * *" if count == 1 else \
            "*/%d * * * *" % count
    match = re.match(r"^every (\d+) ?(hours?|hrs?)$", normalized)
    if match or normalized in ("hourly", "every hour"):
        count = int(match.group(1)) if match else 1
        if not 1 <= count <= 23:
            raise _natural_error(
                original, "every N hours needs N between 1 and 23 "
                "(use \"daily\" for 24)")
        return "0 * * * *" if count == 1 else \
            "0 */%d * * *" % count

    match = re.match(r"^(?:daily|every day)(?: at (.+))?$",
                     normalized)
    if match:
        hour, minute = at_time(match.group(1))
        return "%d %d * * *" % (minute, hour)
    match = re.match(
        r"^(?:every )?(weekdays?|weekends?)(?: at (.+))?$",
        normalized)
    if match:
        hour, minute = at_time(match.group(2))
        dow = "1-5" if match.group(1).startswith("weekday") \
            else "0,6"
        return "%d %d * * %s" % (minute, hour, dow)

    # Monthly forms.
    monthly = re.match(
        r"^(?:monthly|every month)"
        r"(?: on (?:the (\d{1,2})(?:st|nd|rd|th)?"
        r"|day (\d{1,2})))?"
        r"(?: at (.+))?$", normalized)
    if not monthly:
        monthly = re.match(
            r"^on (?:the (\d{1,2})(?:st|nd|rd|th)?"
            r"|day (\d{1,2})) of every month(?: at (.+))?$",
            normalized)
    if monthly:
        day = int(monthly.group(1) or monthly.group(2) or 1)
        if not 1 <= day <= 31:
            raise _natural_error(
                original, "monthly day must be between 1 and 31")
        hour, minute = at_time(monthly.group(3))
        return "%d %d %d * *" % (minute, hour, day)

    match = re.match(
        r"^(?:weekly|every week)(?: on (.+?))?(?: at (.+))?$",
        normalized)
    if match:
        days = _parse_day_list(match.group(1)) \
            if match.group(1) else [0]
        if days is None:
            raise _natural_error(
                original, "unknown day name in %r"
                % match.group(1))
        hour, minute = at_time(match.group(2))
        return "%d %d * * %s" % (
            minute, hour, ",".join(str(d) for d in days))

    match = re.match(r"^(?:every |on )?(.+?)(?: at (.+))?$",
                     normalized)
    if match:
        days = _parse_day_list(match.group(1))
        if days is not None:
            hour, minute = at_time(match.group(2))
            return "%d %d * * %s" % (
                minute, hour, ",".join(str(d) for d in days))
    raise _natural_error(original)


# -- job store ------------------------------------------------------------


def validate_job(job: dict) -> dict:
    """Normalize and validate one job dict. Raises ValueError."""
    if not isinstance(job, dict):
        raise ValueError("cron job must be an object")
    job = dict(job)
    job_id = str(job.get("id", "") or "").strip()
    if not JOB_ID_RE.match(job_id):
        raise ValueError(
            "cron job id %r is invalid: lowercase letters, digits, "
            "dash, underscore" % job_id)
    job["id"] = job_id
    schedule = str(job.get("schedule", "") or "").strip()
    try:
        CronSchedule(schedule)
    except ValueError as cron_error:
        # Not five-field cron: try the natural-language subset and
        # store its canonical form plus the original words. A
        # five-token cron-shaped attempt keeps the precise cron
        # error instead of the natural-language one.
        try:
            canonical = parse_natural_schedule(schedule)
        except ValueError:
            tokens = schedule.split()
            if len(tokens) == 5 and all(
                    re.fullmatch(r"[0-9*,/-]+", token)
                    for token in tokens):
                raise cron_error
            raise
        CronSchedule(canonical)  # invariant: stored form is strict
        job["schedule"] = canonical
        job["schedule_text"] = " ".join(schedule.split())
    else:
        job["schedule"] = " ".join(schedule.split())
        # Plain cron keeps working unchanged. An existing
        # schedule_text is preserved so re-validating a stored
        # natural-language job does not lose its original words.
        # Preserve only text that still parses to this exact
        # schedule, whitespace-collapsed: a hand-edited jobs.json
        # must not make list/show display words (or control
        # characters) that contradict the stored schedule.
        schedule_text = " ".join(
            str(job.get("schedule_text", "") or "").split())
        keep = False
        if schedule_text:
            try:
                keep = parse_natural_schedule(
                    schedule_text) == job["schedule"]
            except ValueError:
                keep = False
        if keep:
            job["schedule_text"] = schedule_text
        else:
            job.pop("schedule_text", None)
    kinds = [kind for kind in ("prompt", "recipe", "skill")
             if str(job.get(kind, "") or "").strip()]
    if len(kinds) != 1:
        raise ValueError(
            "cron job %s needs exactly one of prompt, recipe, or "
            "skill (got %s)" % (job_id, ", ".join(kinds) or "none"))
    job["profile"] = str(job.get("profile", "") or "default")
    job["workspace"] = str(job.get("workspace", "") or "")
    policy = job.get("tool_policy") or {}
    if not isinstance(policy, dict):
        raise ValueError("cron job %s tool_policy must be an object"
                         % job_id)
    job["tool_policy"] = {
        "allow_rules": [str(r) for r in policy.get("allow_rules", [])],
        "deny_rules": [str(r) for r in policy.get("deny_rules", [])],
        "allowed_tools": [str(t) for t in
                          policy.get("allowed_tools", [])],
        "permission_mode": str(
            policy.get("permission_mode", "ask") or "ask"),
    }
    if job["tool_policy"]["permission_mode"] not in (
            "observe", "ask", "plan"):
        raise ValueError(
            "cron job %s permission_mode must be observe, ask, or "
            "plan; trusted and auto are not available "
            "unattended" % job_id)
    budget = job.get("budget") or {}
    if not isinstance(budget, dict):
        raise ValueError("cron job %s budget must be an object"
                         % job_id)
    job["budget"] = {
        "max_iterations": int(budget.get("max_iterations", 0) or 0),
        "max_total_tokens": int(budget.get("max_total_tokens", 0) or 0),
        "max_cost_usd": float(budget.get("max_cost_usd", 0) or 0),
        "max_session_seconds": float(
            budget.get("max_session_seconds", 0) or 0),
    }
    delivery = str(job.get("delivery", "file") or "file")
    if delivery not in DELIVERY_TARGETS:
        raise ValueError(
            "cron job %s delivery must be one of: %s"
            % (job_id, ", ".join(DELIVERY_TARGETS)))
    job["delivery"] = delivery
    job["delivery_target"] = str(job.get("delivery_target", "") or "")
    overlap = str(job.get("overlap", "skip") or "skip")
    if overlap not in OVERLAP_POLICIES:
        raise ValueError("cron job %s overlap must be skip or queue"
                         % job_id)
    job["overlap"] = overlap
    missed = str(job.get("missed", "skip") or "skip")
    if missed not in MISSED_POLICIES:
        raise ValueError(
            "cron job %s missed must be skip or run_once" % job_id)
    job["missed"] = missed
    jitter = job.get("jitter_seconds", 0)
    if isinstance(jitter, bool) or not isinstance(jitter, int) \
            or not 0 <= jitter <= MAX_JITTER_SECONDS:
        raise ValueError(
            "cron job %s jitter_seconds must be an integer "
            "between 0 and %d (got %r)"
            % (job_id, MAX_JITTER_SECONDS, jitter))
    job["jitter_seconds"] = jitter
    # Pending jittered fires are internal state, not user input:
    # sanitize rather than reject, so a hand-edited jobs.json
    # cannot make the whole job vanish on load. The singular
    # pending_fire spelling is accepted and folded into the list.
    raw_pending = job.get("pending_fires")
    entries = list(raw_pending) if isinstance(raw_pending, list) \
        else []
    if job.get("pending_fire"):
        entries.append(job["pending_fire"])
    pending = set()
    for entry in entries:
        parsed = _parse_iso(entry)
        if parsed is not None:
            pending.add(_now_iso(
                parsed.replace(second=0, microsecond=0)))
    job["pending_fires"] = sorted(pending)
    job.pop("pending_fire", None)
    job["enabled"] = bool(job.get("enabled", True))
    job["params"] = job.get("params") or {}
    if not isinstance(job["params"], dict):
        raise ValueError("cron job %s params must be an object"
                         % job_id)
    job.setdefault("created_at", _now_iso())
    job.setdefault("last_tick_at", "")
    job.setdefault("queued", False)
    return job


class CronStore:
    """Jobs, history, and deliveries under one profile cron dir."""

    def __init__(self, cron_dir: str):
        self.cron_dir = os.path.abspath(
            os.path.expanduser(str(cron_dir)))
        self.jobs_path = os.path.join(self.cron_dir, "jobs.json")
        self.history_path = os.path.join(self.cron_dir,
                                         "history.jsonl")
        self.deliveries_dir = os.path.join(self.cron_dir,
                                           "deliveries")
        self.lock_path = os.path.join(self.cron_dir, "daemon.lock")
        self.heartbeat_path = os.path.join(self.cron_dir,
                                           "heartbeat.json")

    # -- jobs ---------------------------------------------------------

    def _raw_jobs(self) -> list:
        # Missing file is an empty store; a corrupt one is
        # quarantined with a loud warning instead of loading as
        # empty and being wiped by the next save (jsonfile).
        data = load_json(
            self.jobs_path, {"jobs": []},
            check=lambda data: isinstance(data, list)
            or (isinstance(data, dict)
                and isinstance(data.get("jobs"), list)))
        jobs = data.get("jobs") if isinstance(data, dict) else data
        return list(jobs or [])

    def load_jobs(self) -> list[dict]:
        result = []
        for job in self._raw_jobs():
            try:
                result.append(validate_job(job))
            except (TypeError, ValueError):
                # Unparseable entries are skipped here but kept
                # verbatim on disk by save_jobs, so one hand-edit
                # typo cannot delete a job on the next save.
                continue
        return result

    def save_jobs(self, jobs: list[dict]) -> None:
        # Preserve unparseable job dicts already on disk verbatim:
        # load_jobs skips them, so writing only the validated list
        # would silently delete them. Re-read the raw file here
        # (not just in load) so a fresh store instance that saves
        # without loading first cannot wipe them either. A dict
        # that validates is the caller's to replace or remove.
        preserved = []
        for raw in self._raw_jobs():
            if not isinstance(raw, dict) or raw in jobs \
                    or raw in preserved:
                continue
            try:
                validate_job(raw)
            except (TypeError, ValueError):
                preserved.append(raw)
        atomic_write_json(self.jobs_path,
                          {"jobs": list(jobs) + preserved})

    def get_job(self, job_id: str):
        for job in self.load_jobs():
            if job["id"] == job_id:
                return job
        return None

    @contextmanager
    def _locked(self):
        """Inter-process lock around load-modify-save.

        Stage 66: the model-facing cron tool multiplies writers
        (gateway, desktop, REPL, daemon tick, operator CLI).
        Without this, two concurrent creates each load, append,
        and save over each other: both report ok, one job silently
        vanishes, and a same-id race lets one human's approval
        effectively create the other job. Same O_EXCL sidecar
        pattern as the vault; callers reload under the lock so
        each writer builds on the previous committed file. Stale
        handling is by lockfile age only (pid liveness is not
        portable to Windows).
        """
        os.makedirs(self.cron_dir, exist_ok=True)
        lock_path = self.jobs_path + ".lock"
        deadline = time.monotonic() + 12.0
        fd = None
        while fd is None:
            try:
                fd = os.open(lock_path,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                             0o600)
            except FileExistsError:
                try:
                    age = time.time() - os.stat(lock_path).st_mtime
                except OSError:
                    continue
                if age > 10.0:
                    try:
                        os.unlink(lock_path)
                    except OSError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise ValueError(
                        "cron store %s is locked by another "
                        "process; retry in a moment" % lock_path)
                time.sleep(0.02)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("%d\n" % os.getpid())
            yield
        finally:
            try:
                os.unlink(lock_path)
            except OSError:
                pass

    def add_job(self, job: dict) -> dict:
        job = validate_job(job)
        with self._locked():
            jobs = self.load_jobs()
            if any(existing["id"] == job["id"] for existing in jobs):
                raise ValueError(
                    "cron job %r already exists" % job["id"])
            jobs.append(job)
            self.save_jobs(jobs)
            return job

    def remove_job(self, job_id: str) -> bool:
        with self._locked():
            jobs = self.load_jobs()
            kept = [job for job in jobs if job["id"] != job_id]
            if len(kept) == len(jobs):
                return False
            self.save_jobs(kept)
            return True

    def set_enabled(self, job_id: str, enabled: bool) -> dict:
        with self._locked():
            jobs = self.load_jobs()
            for job in jobs:
                if job["id"] == job_id:
                    job["enabled"] = bool(enabled)
                    self.save_jobs(jobs)
                    return job
            raise ValueError("unknown cron job %r" % job_id)

    def _update_job(self, job_id: str, **fields) -> None:
        with self._locked():
            jobs = self.load_jobs()
            for job in jobs:
                if job["id"] == job_id:
                    job.update(fields)
                    self.save_jobs(jobs)
                    return

    # -- history --------------------------------------------------------

    def history(self, job_id: str = "", limit: int = 100) -> list[dict]:
        entries = []
        try:
            with open(self.history_path, "r",
                      encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict):
                        entries.append(entry)
        except OSError:
            return []
        if job_id:
            entries = [e for e in entries if e.get("job_id") == job_id]
        return entries[-limit:]

    def _append_history(self, entry: dict) -> dict:
        os.makedirs(self.cron_dir, exist_ok=True)
        with open(self.history_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return entry

    def claimed_keys(self) -> set:
        return {entry.get("idempotency_key")
                for entry in self.history(limit=100000)
                if entry.get("idempotency_key")}

    def running_job_ids(self) -> set:
        """Jobs with a started run and no finish record after it."""
        running = set()
        for entry in self.history(limit=100000):
            if entry.get("status") == "running":
                running.add(entry.get("job_id"))
            elif entry.get("status") in (
                    "finished", "failed", "denied", "skipped"):
                running.discard(entry.get("job_id"))
        return running

    # -- delivery ---------------------------------------------------------

    def deliver(self, job: dict, record: dict, deliver_fn=None) -> dict:
        """Deliver one run result. Returns the delivery record.

        File and log delivery always work. Gateway delivery goes
        through deliver_fn(job, text) when the caller wired a
        gateway; without one it is recorded as undelivered with the
        reason, never silently dropped.
        """
        text = render_delivery(job, record)
        target = job.get("delivery", "file")
        delivery = {"target": target, "ok": False, "detail": ""}
        if target == "none":
            delivery.update(ok=True, detail="delivery disabled")
        elif target == "log":
            path = job.get("delivery_target") or os.path.join(
                self.cron_dir, "deliveries.log")
            try:
                os.makedirs(os.path.dirname(os.path.abspath(path)),
                            exist_ok=True)
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(text + "\n")
                delivery.update(ok=True, detail=path)
            except OSError as exc:
                delivery.update(detail="log delivery failed: %s" % exc)
        elif target == "gateway":
            if deliver_fn is None:
                delivery.update(
                    detail="gateway delivery requested but no "
                           "gateway is configured for profile %s"
                           % job.get("profile", "default"))
            else:
                try:
                    detail = deliver_fn(job, text)
                    delivery.update(ok=True, detail=str(detail or ""))
                except Exception as exc:
                    delivery.update(
                        detail="gateway delivery failed: %s" % exc)
            # A file copy is kept either way, so the result is
            # never only in a chat that may not exist.
            self._write_delivery_file(job, record, text)
        else:  # file
            path = self._write_delivery_file(job, record, text)
            delivery.update(ok=True, detail=path)
        return delivery

    def _write_delivery_file(self, job: dict, record: dict,
                             text: str) -> str:
        os.makedirs(self.deliveries_dir, exist_ok=True)
        stamp = (record.get("finished_at") or _now_iso()).replace(
            ":", "").replace("-", "")
        path = os.path.join(
            self.deliveries_dir,
            "%s-%s.txt" % (job["id"], stamp))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
        return path


def render_delivery(job: dict, record: dict) -> str:
    lines = [
        "Styx cron job %s (profile %s)" % (
            job["id"], job.get("profile", "default")),
        "Status: %s" % record.get("status", "unknown"),
        "Scheduled: %s" % record.get("scheduled_for", ""),
        "Finished: %s" % record.get("finished_at", ""),
    ]
    if record.get("session_id"):
        lines.append("Session: %s" % record["session_id"])
    denied = record.get("denied_actions") or []
    if denied:
        lines.append(
            "Denied by unattended policy (%d):" % len(denied))
        for item in denied:
            lines.append("  - %s" % item)
    summary = str(record.get("summary", "") or "").strip()
    if summary:
        lines.append("")
        lines.append(summary)
    if record.get("error"):
        lines.append("")
        lines.append("Error: %s" % record["error"])
    return "\n".join(lines)


def idempotency_key(job_id: str, scheduled_for: datetime) -> str:
    raw = "%s|%s" % (job_id, scheduled_for.strftime("%Y-%m-%dT%H:%M"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def jitter_offset_seconds(job_id: str, scheduled_for: datetime,
                          jitter_seconds: int) -> int:
    """Deterministic delay in [0, jitter_seconds] for one fire.

    Hashed from the job id and scheduled minute only, so the same
    fire gets the same offset on every tick and after a restart,
    while different jobs (or minutes) spread across the window.
    An aware scheduled_for is normalized to UTC first, so the
    offset does not depend on which timezone representation the
    caller happened to hold.
    """
    if isinstance(jitter_seconds, bool) \
            or not isinstance(jitter_seconds, int) \
            or jitter_seconds <= 0:
        return 0
    moment = scheduled_for
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    raw = "jitter|%s|%s" % (
        job_id, moment.strftime("%Y-%m-%dT%H:%M"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return int(digest[:16], 16) % (jitter_seconds + 1)


def _jitter_fields(job: dict, scheduled_for: datetime,
                   offset: int) -> dict:
    """Audit fields for a jittered fire; empty when no jitter."""
    configured = job.get("jitter_seconds", 0) or 0
    if not configured and not offset:
        return {}
    return {
        "jitter_seconds": configured,
        "jitter_offset_seconds": offset,
        "effective_at": _now_iso(
            scheduled_for + timedelta(seconds=offset)),
    }


# -- tick and daemon --------------------------------------------------------


def run_job_once(store: CronStore, job: dict, runner,
                 scheduled_for: datetime, deliver_fn=None,
                 trigger: str = "schedule",
                 jitter_offset_seconds: int | None = None) -> dict:
    """Execute one fire through runner(job) -> result dict.

    The runner owns the agent execution and the unattended policy;
    this function owns claiming, history, and delivery. Result
    dict keys: status, summary, session_id, denied_actions, error.
    """
    key = idempotency_key(job["id"], scheduled_for)
    # Jitter audit fields only for a scheduled fire that went
    # through tick's jitter path; a manual run-now of a jittered
    # job was not delayed and must not claim it was.
    jitter_fields = _jitter_fields(
        job, scheduled_for, jitter_offset_seconds) \
        if trigger == "schedule" \
        and jitter_offset_seconds is not None else {}
    if trigger == "schedule" and key in store.claimed_keys():
        return {"job_id": job["id"], "status": "duplicate",
                "idempotency_key": key,
                "scheduled_for": _now_iso(scheduled_for),
                "profile": job.get("profile", "default"),
                **jitter_fields}
    started = datetime.now(timezone.utc)
    base = {
        "job_id": job["id"],
        "profile": job.get("profile", "default"),
        "trigger": trigger,
        "scheduled_for": _now_iso(scheduled_for),
        "idempotency_key": key if trigger == "schedule" else
            "%s-%s" % (key, trigger),
        "started_at": _now_iso(started),
        **jitter_fields,
    }
    store._append_history({**base, "status": "running"})
    try:
        result = runner(job) or {}
    except Exception as exc:
        result = {"status": "failed", "error": str(exc),
                  "summary": ""}
    denied = list(result.get("denied_actions") or [])
    status = str(result.get("status", "failed") or "failed")
    if status == "finished" and denied:
        status = "finished_with_denials"
    record = {
        **base,
        "status": status,
        "finished_at": _now_iso(),
        "summary": str(result.get("summary", "") or ""),
        "session_id": str(result.get("session_id", "") or ""),
        "denied_actions": denied,
        "error": str(result.get("error", "") or ""),
        "usage": result.get("usage") or {},
    }
    record["delivery"] = store.deliver(job, record,
                                       deliver_fn=deliver_fn)
    store._append_history(record)
    return record


def tick(store: CronStore, runner, now: datetime | None = None,
         deliver_fn=None, dry_run: bool = False) -> list[dict]:
    """One supervisor pass: run every due job once.

    `now` is local time (schedule semantics). Due means a fire in
    (last_tick, now]; a job seen for the first time only records
    its baseline, so adding a job never fires it retroactively,
    unless its missed policy is run_once and a fire is already due
    this minute. A jittered due fire whose effective time is
    still ahead is persisted as pending instead of running, and
    runs on the first tick at or after its effective time.
    """
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    results: list[dict] = []
    running = store.running_job_ids()
    claimed = None  # loaded lazily, only if a job has pending
    for job in store.load_jobs():
        if not job.get("enabled", True):
            # Disabled pauses everything, pending jittered fires
            # included: they stay persisted and do not run until
            # the job is re-enabled (then still schedule-checked).
            continue
        schedule = CronSchedule(job["schedule"])
        last_tick = _parse_iso(job.get("last_tick_at", ""))
        if last_tick is not None:
            last_local = last_tick.astimezone(now.tzinfo)
        else:
            last_local = None
        due: list[datetime] = []
        if last_local is None:
            # First sight: baseline only, except a fire due in the
            # current minute counts under run_once.
            if job["missed"] == "run_once" and schedule.matches(now):
                due = [now.replace(second=0, microsecond=0)]
        else:
            fires = schedule.fires_between(last_local, now)
            if fires:
                if job["missed"] == "run_once":
                    due = [fires[-1]]
                else:
                    # Missed skip: only a fire in the current
                    # minute is on time; older ones are dropped.
                    current = now.replace(second=0, microsecond=0)
                    due = [f for f in fires if f == current]
        # Pending jittered fires from earlier ticks, revalidated:
        # a minute that no longer matches an edited schedule, or
        # one already claimed in history, is dropped rather than
        # fired wrongly. A removed job never reaches here at all.
        pending: list[datetime] = []
        if job.get("pending_fires") and claimed is None:
            claimed = store.claimed_keys()
        for raw in job.get("pending_fires", []):
            parsed = _parse_iso(raw)
            if parsed is None:
                continue
            fire = parsed.astimezone(now.tzinfo).replace(
                second=0, microsecond=0)
            if not schedule.matches(fire):
                continue
            if idempotency_key(job["id"], fire) in claimed:
                continue
            if fire not in pending:
                pending.append(fire)
        # Fresh due fires and pending fires are one candidate set
        # (a fire can be both if last_tick_at never advanced past
        # it); jitter then splits ready from still-deferred.
        candidates = {}
        for fire in pending + due:
            offset = jitter_offset_seconds(
                job["id"], fire, job.get("jitter_seconds", 0))
            candidates[fire] = (offset,
                                fire + timedelta(seconds=offset))
        ready = []
        deferred = []
        for fire in sorted(candidates,
                           key=lambda f: (candidates[f][1], f)):
            offset, effective = candidates[fire]
            entry = (fire, offset, effective)
            if effective <= now:
                ready.append(entry)
            else:
                deferred.append(entry)
        queued = bool(job.get("queued"))
        if dry_run:
            # Report every candidate with its jitter/effective
            # time, deferred ones included; persist nothing: no
            # pending write, no last_tick_at advance.
            for fire, offset, effective in ready + deferred:
                record = {
                    "job_id": job["id"], "status": "would_run",
                    "profile": job["profile"],
                    "scheduled_for": _now_iso(fire),
                    "idempotency_key": idempotency_key(
                        job["id"], fire),
                    **_jitter_fields(job, fire, offset),
                }
                if effective > now:
                    record["deferred"] = True
                results.append(record)
            if queued and not ready:
                results.append({
                    "job_id": job["id"], "status": "would_run",
                    "profile": job["profile"],
                    "scheduled_for": _now_iso(now),
                    "trigger": "queued"})
            continue
        # Advance last_tick_at and persist the deferred set in
        # one write, before any run: ready fires leave pending
        # here, and run_job_once claims their idempotency key in
        # history before the runner starts, so a crash mid-run
        # cannot re-fire them either.
        store._update_job(
            job["id"], last_tick_at=_now_iso(now),
            pending_fires=[_now_iso(fire)
                           for fire, _offset, _eff in deferred])
        if not ready and queued and job["id"] not in running:
            store._update_job(job["id"], queued=False)
            results.append(run_job_once(
                store, job, runner, now, deliver_fn=deliver_fn,
                trigger="queued"))
            continue
        for fire, offset, _effective in ready:
            jitter_fields = _jitter_fields(job, fire, offset)
            if job["id"] in running:
                # Overlap is judged now, at actual run time, not
                # when the fire was first seen due.
                if job["overlap"] == "queue":
                    store._update_job(job["id"], queued=True)
                    record = {
                        "job_id": job["id"], "status": "queued",
                        "profile": job["profile"],
                        "scheduled_for": _now_iso(fire),
                        "finished_at": _now_iso(),
                        "summary": "queued behind a running "
                                   "instance (overlap policy)",
                        "denied_actions": [],
                        **jitter_fields,
                    }
                    store._append_history(record)
                    results.append(record)
                else:
                    record = {
                        "job_id": job["id"], "status": "skipped",
                        "profile": job["profile"],
                        "scheduled_for": _now_iso(fire),
                        "finished_at": _now_iso(),
                        "summary": "skipped: previous run still "
                                   "active (overlap policy skip)",
                        "denied_actions": [],
                        "idempotency_key": idempotency_key(
                            job["id"], fire),
                        **jitter_fields,
                    }
                    store._append_history(record)
                    results.append(record)
                continue
            results.append(run_job_once(
                store, job, runner, fire, deliver_fn=deliver_fn,
                jitter_offset_seconds=offset))
            running.discard(job["id"])
    return results


class DaemonLock:
    """Single-daemon lock file with stale detection."""

    def __init__(self, store: CronStore):
        self.store = store
        self.acquired = False

    def acquire(self) -> bool:
        os.makedirs(self.store.cron_dir, exist_ok=True)
        if os.path.exists(self.store.lock_path):
            try:
                with open(self.store.lock_path, "r",
                          encoding="utf-8") as handle:
                    holder = json.load(handle)
                pid = int(holder.get("pid", 0) or 0)
            except (OSError, ValueError):
                pid = 0
            if pid and pid != os.getpid() and _pid_alive(pid):
                return False
        with open(self.store.lock_path, "w", encoding="utf-8") as handle:
            json.dump({"pid": os.getpid(), "started_at": _now_iso()},
                      handle)
            handle.write("\n")
        self.acquired = True
        return True

    def heartbeat(self, note: str = "") -> None:
        os.makedirs(self.store.cron_dir, exist_ok=True)
        with open(self.store.heartbeat_path, "w",
                  encoding="utf-8") as handle:
            json.dump({"pid": os.getpid(), "at": _now_iso(),
                       "note": note}, handle)
            handle.write("\n")

    def release(self) -> None:
        if self.acquired:
            try:
                os.remove(self.store.lock_path)
            except OSError:
                pass
            self.acquired = False


def _pid_alive(pid: int) -> bool:
    return pid_alive(pid)


def daemon_loop(store: CronStore, runner, deliver_fn=None,
                interval_seconds: float = 20.0,
                max_ticks: int | None = None,
                sleep_fn=time.sleep) -> int:
    """Foreground supervisor. Returns ticks run; raises on lock."""
    lock = DaemonLock(store)
    if not lock.acquire():
        raise ValueError(
            "another cron daemon holds %s; refusing to start a "
            "second one" % store.lock_path)
    ticks = 0
    try:
        while max_ticks is None or ticks < max_ticks:
            lock.heartbeat("tick %d" % (ticks + 1))
            tick(store, runner, deliver_fn=deliver_fn)
            ticks += 1
            if max_ticks is not None and ticks >= max_ticks:
                break
            sleep_fn(max(1.0, float(interval_seconds)))
    finally:
        lock.release()
    return ticks
