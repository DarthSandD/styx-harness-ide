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
matches. Times are local time, like system cron. No seconds field,
no @daily aliases, no names; anything outside the subset is a
clear error, never a guess.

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
from datetime import datetime, timedelta, timezone

JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
OVERLAP_POLICIES = ("skip", "queue")
MISSED_POLICIES = ("skip", "run_once")
DELIVERY_TARGETS = ("file", "log", "gateway", "none")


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
    CronSchedule(schedule)  # raises with a clear message
    job["schedule"] = " ".join(schedule.split())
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
            "plan; trusted is not available unattended" % job_id)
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

    def load_jobs(self) -> list[dict]:
        try:
            with open(self.jobs_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return []
        jobs = data.get("jobs") if isinstance(data, dict) else data
        result = []
        for job in jobs or []:
            try:
                result.append(validate_job(job))
            except ValueError:
                continue
        return result

    def save_jobs(self, jobs: list[dict]) -> None:
        os.makedirs(self.cron_dir, exist_ok=True)
        tmp = self.jobs_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump({"jobs": jobs}, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.jobs_path)

    def get_job(self, job_id: str):
        for job in self.load_jobs():
            if job["id"] == job_id:
                return job
        return None

    def add_job(self, job: dict) -> dict:
        job = validate_job(job)
        jobs = self.load_jobs()
        if any(existing["id"] == job["id"] for existing in jobs):
            raise ValueError("cron job %r already exists" % job["id"])
        jobs.append(job)
        self.save_jobs(jobs)
        return job

    def remove_job(self, job_id: str) -> bool:
        jobs = self.load_jobs()
        kept = [job for job in jobs if job["id"] != job_id]
        if len(kept) == len(jobs):
            return False
        self.save_jobs(kept)
        return True

    def set_enabled(self, job_id: str, enabled: bool) -> dict:
        jobs = self.load_jobs()
        for job in jobs:
            if job["id"] == job_id:
                job["enabled"] = bool(enabled)
                self.save_jobs(jobs)
                return job
        raise ValueError("unknown cron job %r" % job_id)

    def _update_job(self, job_id: str, **fields) -> None:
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


# -- tick and daemon --------------------------------------------------------


def run_job_once(store: CronStore, job: dict, runner,
                 scheduled_for: datetime, deliver_fn=None,
                 trigger: str = "schedule") -> dict:
    """Execute one fire through runner(job) -> result dict.

    The runner owns the agent execution and the unattended policy;
    this function owns claiming, history, and delivery. Result
    dict keys: status, summary, session_id, denied_actions, error.
    """
    key = idempotency_key(job["id"], scheduled_for)
    if trigger == "schedule" and key in store.claimed_keys():
        return {"job_id": job["id"], "status": "duplicate",
                "idempotency_key": key,
                "scheduled_for": _now_iso(scheduled_for),
                "profile": job.get("profile", "default")}
    started = datetime.now(timezone.utc)
    base = {
        "job_id": job["id"],
        "profile": job.get("profile", "default"),
        "trigger": trigger,
        "scheduled_for": _now_iso(scheduled_for),
        "idempotency_key": key if trigger == "schedule" else
            "%s-%s" % (key, trigger),
        "started_at": _now_iso(started),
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
    this minute.
    """
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    results: list[dict] = []
    running = store.running_job_ids()
    for job in store.load_jobs():
        if not job.get("enabled", True):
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
        queued = bool(job.get("queued"))
        if dry_run:
            for fire in due:
                results.append({
                    "job_id": job["id"], "status": "would_run",
                    "profile": job["profile"],
                    "scheduled_for": _now_iso(fire),
                    "idempotency_key": idempotency_key(
                        job["id"], fire),
                })
            if queued and not due:
                results.append({
                    "job_id": job["id"], "status": "would_run",
                    "profile": job["profile"],
                    "scheduled_for": _now_iso(now),
                    "trigger": "queued"})
            continue
        store._update_job(job["id"], last_tick_at=_now_iso(now))
        if not due and queued and job["id"] not in running:
            store._update_job(job["id"], queued=False)
            results.append(run_job_once(
                store, job, runner, now, deliver_fn=deliver_fn,
                trigger="queued"))
            continue
        for fire in due:
            if job["id"] in running:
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
                    }
                    store._append_history(record)
                    results.append(record)
                continue
            results.append(run_job_once(
                store, job, runner, fire, deliver_fn=deliver_fn))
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
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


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
