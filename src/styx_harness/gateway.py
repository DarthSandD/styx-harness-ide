"""Messaging gateway (Stage 5).

Channel-neutral core plus adapters. The core owns identity
mapping (platform user -> principal -> profile and permissions),
per-chat session routing, the allowlist, per-channel tool
restrictions, and in-chat exact approvals. Adapters own the wire.

Telegram is implemented over the Bot API with stdlib urllib: long
polling getUpdates and sendMessage. The bot token comes from the
STYX_TELEGRAM_TOKEN environment variable only. It is never read
from a config file, never written to state or logs, and every
string that leaves this module is redacted. STYX_TELEGRAM_API_BASE
can point at a local stub server for tests; the default is
https://api.telegram.org. Discord is implemented over its REST
API (STYX_DISCORD_TOKEN, STYX_DISCORD_CHANNELS): configured
channels are polled instead of holding a gateway websocket, so
receive latency is bounded by the poll interval, and the bot
needs Discord's Message Content intent for message text. Slack
is implemented over the Web API (STYX_SLACK_TOKEN,
STYX_SLACK_CHANNELS): configured channels are polled with
conversations.history instead of holding a Socket Mode or
Events API connection, with the same poll-interval latency
trade-off, stated plainly rather than hidden. Email is
implemented over stdlib imaplib/smtplib (STYX_EMAIL_ADDRESS,
STYX_EMAIL_PASSWORD, STYX_EMAIL_IMAP_HOST,
STYX_EMAIL_SMTP_HOST): the mailbox is polled by UID, replies
go out over SMTP, and the same pairing and hash-bound exact
approvals apply. Honest limit: the sender address is the
identity, and a From header can be spoofed where the receiving
provider does not enforce SPF/DKIM/DMARC, so a dedicated
mailbox on a provider that enforces them is the safe setup;
messages whose Authentication-Results header reports a DMARC
failure are dropped, and auto-submitted mail is ignored so
replies cannot loop. Signal is implemented over a locally
running signal-cli-rest-api instance (STYX_SIGNAL_NUMBER,
STYX_SIGNAL_API_BASE, default http://127.0.0.1:8080): receive
polls GET /v1/receive, send posts to /v2/send, and the same
pairing and hash-bound exact approvals apply. Honest limit:
the operator must run and register signal-cli themselves;
Styx bundles no Signal registration, linking, or key material,
and the registered number is an identifier, not a credential.

WhatsApp is implemented over Meta's official WhatsApp Business
Platform Cloud API (STYX_WHATSAPP_TOKEN,
STYX_WHATSAPP_PHONE_NUMBER_ID, STYX_WHATSAPP_VERIFY_TOKEN,
STYX_WHATSAPP_APP_SECRET): sending posts text to the Graph API
messages edge, receiving is a local webhook HTTP server that
answers Meta's verification handshake and only accepts POSTs
whose X-Hub-Signature-256 HMAC matches the app secret. Honest
limits: the operator must create the Meta app/business account
themselves and expose the webhook at a public HTTPS URL (a
tunnel or reverse proxy in front of the loopback listener);
free-form text only sends inside Meta's 24-hour customer
service window, outside it an approved template is required
and templates are not implemented; no unofficial linked-device
bridge is bundled, so a personal number cannot be driven.

One run at a time per chat. Task messages that arrive while a
chat's run is active (a webhook burst, a second message during a
long task) queue instead of racing the same session: distinct
queued events from the same principal combine into a single
follow-up run, in arrival order, with one reply. A redelivered
event (same platform message id, while queued, running, or
recently finished) is dropped as a duplicate and never runs
twice. Pairing and approval replies bypass the queue, so an
approval can always reach the run waiting for it. Different
chats still run concurrently, and the per-chat queue is capped:
past the cap the sender is told plainly instead of the message
vanishing.

Approvals in chat are exact approvals, same as the terminal: the
approval prompt shows the exact command or key and a short hash
bound to it. The reply must be `approve <hash>` or `deny <hash>`
from an allowlisted principal in the same chat. A bare "yes"
approves nothing. Timeout fails closed: the action is denied and
recorded.

State lives in the profile gateway directory
(<profile-home>/gateway/): allowlist.json (principals),
sessions.json (chat routing), approvals.jsonl (audit). The token
is never in any of them.
"""
from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import hmac
import imaplib
import json
import os
import re
import secrets
import smtplib
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from styx_harness.jsonfile import atomic_write_json, load_json
from styx_harness.logging.audit import redact_text

DEFAULT_TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_DISCORD_API_BASE = "https://discord.com/api/v10"
DEFAULT_SLACK_API_BASE = "https://slack.com/api"
DEFAULT_SIGNAL_API_BASE = "http://127.0.0.1:8080"
DEFAULT_WHATSAPP_API_BASE = "https://graph.facebook.com"
DEFAULT_WHATSAPP_GRAPH_VERSION = "v26.0"
DEFAULT_WHATSAPP_WEBHOOK_HOST = "127.0.0.1"
DEFAULT_WHATSAPP_WEBHOOK_PORT = 18767
APPROVAL_TIMEOUT_SECONDS = 300.0
PAIRING_CODE_TTL_SECONDS = 600.0
# Per-chat task queue: distinct events waiting behind the active
# run combine into one follow-up run. The cap is a flood guard,
# not a workflow limit; past it the sender gets a plain refusal.
MAX_QUEUED_PER_CHAT = 20
# Finished message ids remembered per chat for duplicate drops.
RECENT_MESSAGE_IDS_PER_CHAT = 100


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def approval_hash(key: str, cwd: str = "") -> str:
    raw = "%s|%s" % (key, cwd)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


@dataclass
class InboundMessage:
    channel: str
    platform_user_id: str
    chat_id: str
    text: str
    platform_username: str = ""
    message_id: str = ""


@dataclass
class Principal:
    channel: str
    platform_user_id: str
    profile: str = "default"
    permission_mode: str = "ask"
    allowed_tools: list = field(default_factory=list)
    label: str = ""

    def to_dict(self) -> dict:
        return {
            "channel": self.channel,
            "platform_user_id": self.platform_user_id,
            "profile": self.profile,
            "permission_mode": self.permission_mode,
            "allowed_tools": list(self.allowed_tools),
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Principal":
        return cls(
            channel=str(data.get("channel", "")),
            platform_user_id=str(data.get("platform_user_id", "")),
            profile=str(data.get("profile", "default") or "default"),
            permission_mode=str(
                data.get("permission_mode", "ask") or "ask"),
            allowed_tools=[str(t) for t in
                           data.get("allowed_tools", [])],
            label=str(data.get("label", "") or ""),
        )


class GatewayStore:
    """Allowlist, chat routing, and approval audit for one profile."""

    def __init__(self, gateway_dir: str):
        self.gateway_dir = os.path.abspath(
            os.path.expanduser(str(gateway_dir)))
        self.allowlist_path = os.path.join(self.gateway_dir,
                                           "allowlist.json")
        self.sessions_path = os.path.join(self.gateway_dir,
                                          "sessions.json")
        self.approvals_path = os.path.join(self.gateway_dir,
                                           "approvals.jsonl")
        self.pairing_path = os.path.join(self.gateway_dir,
                                         "pairing.json")
        self._lock = threading.Lock()

    def _read_json(self, path, default, check=None):
        if check is None:
            # Pairing code: short-lived, a corrupt file just means
            # no active code; keep the old quiet-empty behavior.
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    return json.load(handle)
            except (OSError, ValueError):
                return default
        # Allowlist/sessions: missing is empty, corrupt is
        # quarantined with a loud warning instead of loading as
        # empty and being wiped by the next save (jsonfile).
        return load_json(path, default, check=check)

    def _write_json(self, path, data) -> None:
        atomic_write_json(path, data)

    # -- allowlist ------------------------------------------------------

    def principals(self) -> list[Principal]:
        data = self._read_json(
            self.allowlist_path, {},
            check=lambda data: isinstance(data, dict)
            and isinstance(data.get("principals", []), list))
        entries = data.get("principals", []) if isinstance(
            data, dict) else []
        return [Principal.from_dict(entry) for entry in entries
                if isinstance(entry, dict)]

    def find_principal(self, channel: str, platform_user_id: str):
        for principal in self.principals():
            if principal.channel == channel and \
                    principal.platform_user_id == str(platform_user_id):
                return principal
        return None

    def add_principal(self, principal: Principal) -> Principal:
        with self._lock:
            principals = [p for p in self.principals()
                           if not (p.channel == principal.channel
                                   and p.platform_user_id
                                   == principal.platform_user_id)]
            principals.append(principal)
            self._write_json(self.allowlist_path, {
                "principals": [p.to_dict() for p in principals]})
        return principal

    # -- pairing ----------------------------------------------------------

    def create_pairing_code(self, channel: str, profile: str,
                            permission_mode: str = "ask",
                            allowed_tools=None) -> dict:
        code = "%06d" % secrets.randbelow(1000000)
        record = {
            "code": code,
            "channel": channel,
            "profile": profile,
            "permission_mode": permission_mode,
            "allowed_tools": list(allowed_tools or []),
            "created_at": time.time(),
            "expires_at": time.time() + PAIRING_CODE_TTL_SECONDS,
        }
        with self._lock:
            self._write_json(self.pairing_path, record)
        return record

    def redeem_pairing_code(self, channel: str, code: str,
                            platform_user_id: str,
                            label: str = ""):
        with self._lock:
            record = self._read_json(self.pairing_path, {})
            if not isinstance(record, dict) or not record.get("code"):
                return None, "no pairing code is active"
            if time.time() > float(record.get("expires_at", 0)):
                return None, "pairing code expired; create a new one"
            if record.get("channel") != channel:
                return None, "pairing code is for another channel"
            if not secrets.compare_digest(
                    str(record["code"]), str(code).strip()):
                return None, "pairing code does not match"
            # One use only: burn it before adding the principal.
            try:
                os.remove(self.pairing_path)
            except OSError:
                pass
        principal = Principal(
            channel=channel,
            platform_user_id=str(platform_user_id),
            profile=str(record.get("profile", "default")),
            permission_mode=str(
                record.get("permission_mode", "ask")),
            allowed_tools=list(record.get("allowed_tools", [])),
            label=label)
        self.add_principal(principal)
        return principal, ""

    # -- chat session routing --------------------------------------------

    def chat_session(self, channel: str, chat_id: str) -> dict:
        data = self._read_json(
            self.sessions_path, {},
            check=lambda data: isinstance(data, dict)
            and isinstance(data.get("chats", {}), dict))
        chats = data.get("chats", {}) if isinstance(data, dict) else {}
        return dict(chats.get("%s:%s" % (channel, chat_id), {}))

    def bind_chat_session(self, channel: str, chat_id: str,
                          session_id: str, profile: str) -> None:
        with self._lock:
            data = self._read_json(
                self.sessions_path, {},
                check=lambda data: isinstance(data, dict)
                and isinstance(data.get("chats", {}), dict))
            chats = data.get("chats", {}) if isinstance(
                data, dict) else {}
            chats["%s:%s" % (channel, chat_id)] = {
                "session_id": session_id,
                "profile": profile,
                "updated_at": _now_iso(),
            }
            self._write_json(self.sessions_path, {"chats": chats})

    def record_approval(self, entry: dict) -> None:
        os.makedirs(self.gateway_dir, exist_ok=True)
        safe = {key: redact_text(str(value))
                if isinstance(value, str) else value
                for key, value in entry.items()}
        safe.setdefault("at", _now_iso())
        with self._lock:
            with open(self.approvals_path, "a",
                      encoding="utf-8") as handle:
                handle.write(json.dumps(safe, sort_keys=True) + "\n")


class PendingApproval:
    def __init__(self, channel, chat_id, key, cwd, risk, reasons,
                 profile, detail=None):
        self.channel = channel
        self.chat_id = str(chat_id)
        self.key = key
        self.cwd = cwd
        self.risk = risk
        self.reasons = list(reasons or [])
        self.profile = profile
        # Exact detail (e.g. the cron card: schedule, prompt,
        # policy). Without it a gateway approval is a rubber
        # stamp on a hash; senders chunk long text honestly.
        self.detail = detail if isinstance(detail, dict) else {}
        self.hash = approval_hash(key, cwd)
        self.event = threading.Event()
        self.verdict = None  # True, False, or "cancel"
        self.created_at = time.time()

    def prompt_text(self) -> str:
        lines = [
            "Approval required (%s risk, profile %s)."
            % (self.risk, self.profile),
            "Exact command or key: %s" % self.key,
            "Working directory: %s" % self.cwd,
        ]
        if self.reasons:
            lines.append("Why: %s" % "; ".join(self.reasons))
        if self.detail.get("diff"):
            lines.append("Exact detail:")
            lines.append(str(self.detail["diff"]))
        lines.append(
            "Reply exactly: approve %s   or   deny %s"
            % (self.hash, self.hash))
        lines.append(
            "The hash binds this approval to the exact command "
            "above. Anything else approves nothing.")
        return redact_text("\n".join(lines))


@dataclass
class _QueuedTask:
    principal: Principal
    message: InboundMessage
    text: str
    wake_depth: int = 0
    event: threading.Event = field(
        default_factory=threading.Event)
    result: dict | None = None

    @property
    def principal_key(self) -> tuple:
        # Only one principal's queued events may combine into a
        # single run: a shared chat must never merge two users'
        # tasks under one profile or permission set.
        return (self.principal.channel,
                self.principal.platform_user_id,
                self.principal.profile,
                self.principal.permission_mode,
                tuple(self.principal.allowed_tools or ()))


class GatewayCore:
    """Channel-neutral routing and approval logic.

    runner(principal, chat_id, text, approval_callback) -> dict
    with summary, session_id, status, denied_actions. send_fn(
    channel, chat_id, text) delivers a reply. The core never talks
    to a network itself.

    Task messages serialize per (channel, chat): one active run,
    distinct events arriving during it queue and combine into a
    single follow-up run per principal. handle_message blocks
    until the caller's batch finishes, which matches the adapter
    contract (one thread per inbound message); pairing and
    approval replies never queue.
    """

    def __init__(self, store: GatewayStore, runner, send_fn,
                 approval_timeout: float = APPROVAL_TIMEOUT_SECONDS,
                 channel_tools: dict | None = None):
        self.store = store
        self.runner = runner
        self.send_fn = send_fn
        self.approval_timeout = float(approval_timeout)
        # Per-channel tool restrictions, intersected with the
        # principal's own list. Example: {"telegram": ["read"]}.
        self.channel_tools = channel_tools or {}
        self._pending: dict[tuple, PendingApproval] = {}
        self._lock = threading.Lock()
        # (channel, chat_id) -> {"running": bool, "pending": [...],
        # "active_ids": set, "recent_ids": [oldest..newest]}
        self._chat_state: dict[tuple, dict] = {}

    def effective_tools(self, principal: Principal):
        lists = []
        if principal.allowed_tools:
            lists.append(set(principal.allowed_tools))
        channel_list = self.channel_tools.get(principal.channel)
        if channel_list:
            lists.append(set(channel_list))
        if not lists:
            return None
        effective = lists[0]
        for other in lists[1:]:
            effective &= other
        return sorted(effective)

    def handle_message(self, message: InboundMessage) -> dict:
        text = (message.text or "").strip()
        # Pairing is the one thing a non-allowlisted user may do,
        # and only with a fresh operator-created code.
        if text.lower().startswith("pair "):
            code = text[5:].strip()
            principal, error = self.store.redeem_pairing_code(
                message.channel, code, message.platform_user_id,
                label=message.platform_username)
            if principal is None:
                reply = "Pairing refused: %s." % error
                self._send(message, reply)
                return {"status": "pairing_refused", "reply": reply,
                        "profile": ""}
            reply = ("Paired. You are allowlisted for profile %s "
                     "with permission mode %s. Send a task."
                     % (principal.profile, principal.permission_mode))
            self._send(message, reply)
            return {"status": "paired", "reply": reply,
                    "profile": principal.profile}

        principal = self.store.find_principal(
            message.channel, message.platform_user_id)
        if principal is None:
            reply = ("Not allowlisted. Ask the operator to run "
                     "`styx gateway %s pair` and send the code as: "
                     "pair <code>" % message.channel)
            self._send(message, reply)
            return {"status": "refused_not_allowlisted",
                    "reply": reply, "profile": ""}

        # Approval replies are consumed by the pending approval,
        # never treated as a new task.
        approval_reply = self._match_approval_reply(message, text)
        if approval_reply is not None:
            return approval_reply

        return self._dispatch_task(principal, message, text)

    def queue_status(self) -> dict:
        """Per-chat run/queue depth, for status surfaces."""
        with self._lock:
            return {
                "%s:%s" % key: {
                    "running": bool(state["running"]),
                    "queued": len(state["pending"]),
                }
                for key, state in sorted(self._chat_state.items())
                if state["running"] or state["pending"]
            }

    @staticmethod
    def _event_id(message) -> str:
        # Duplicate identity is sender + platform id: some
        # adapters (Signal) only carry a timestamp, which two
        # senders in one group chat can share.
        message_id = str(message.message_id or "")
        if not message_id:
            return ""
        return "%s:%s" % (message.platform_user_id, message_id)

    def wake(self, principal, chat_id, text, wake_id,
             wake_depth=1) -> dict:
        """Wake an idle chat session from an async shell hook.

        Re-validates the principal against the allowlist (a hook
        must not resurrect a removed or changed principal), then
        reuses the per-chat queue: idle chats run immediately,
        busy chats queue behind the active run, a redelivered
        wake_id drops as a duplicate. The reply goes to the chat
        like any other run, under the principal's permission
        mode and exact-approval flow.
        """
        current = self.store.find_principal(
            principal.channel, principal.platform_user_id)
        if current is None or current.profile != principal.profile \
                or current.permission_mode != \
                principal.permission_mode:
            return {"status": "wake_refused_principal",
                    "reply": "", "profile": principal.profile,
                    "session_id": "", "denied_actions": []}
        message = InboundMessage(
            channel=principal.channel,
            platform_user_id=principal.platform_user_id,
            chat_id=str(chat_id), text=text,
            message_id="hook-wake:%s" % wake_id)
        return self._dispatch_task(current, message, text,
                                   wake_depth=wake_depth)

    def _dispatch_task(self, principal, message, text,
                       wake_depth=0) -> dict:
        key = (message.channel, str(message.chat_id))
        entry = _QueuedTask(principal, message, text,
                            wake_depth=wake_depth)
        message_id = self._event_id(message)
        with self._lock:
            state = self._chat_state.setdefault(key, {
                "running": False, "pending": [],
                "active_ids": set(), "recent_ids": []})
            if message_id and (
                    message_id in state["active_ids"]
                    or message_id in state["recent_ids"]
                    or any(self._event_id(e.message) == message_id
                           for e in state["pending"])):
                # Redelivery of an event already queued, running,
                # or recently finished: never run it twice, and
                # send no second reply.
                return {"status": "duplicate_dropped", "reply": "",
                        "profile": principal.profile,
                        "session_id": "", "denied_actions": [],
                        "duplicate": True, "queued": False,
                        "batch_size": 0}
            if state["running"]:
                if len(state["pending"]) >= MAX_QUEUED_PER_CHAT:
                    reply = (
                        "Queue full for this chat (%d tasks already "
                        "waiting behind the active run). Nothing "
                        "was queued; send it again when the current "
                        "run finishes." % MAX_QUEUED_PER_CHAT)
                    result = {"status": "queue_full",
                              "reply": reply,
                              "profile": principal.profile,
                              "session_id": "",
                              "denied_actions": [],
                              "queued": False, "batch_size": 0}
                    entry.result = result
                else:
                    state["pending"].append(entry)
                queued = entry.result is None
            else:
                state["running"] = True
                state["active_ids"] = (
                    {message_id} if message_id else set())
                queued = False
        if entry.result is not None:
            self._send(message, entry.result["reply"])
            return entry.result
        if queued:
            entry.event.wait()
            return entry.result
        # Leader: run this batch, then keep draining queued
        # distinct events into single follow-up runs until the
        # chat is idle. Every waiter is released exactly once,
        # even when a run or a reply send fails.
        try:
            result = self._run_batch([entry])
            while True:
                with self._lock:
                    state = self._chat_state[key]
                    if not state["pending"]:
                        state["running"] = False
                        state["active_ids"] = set()
                        break
                    first = state["pending"][0]
                    batch = [first]
                    rest = []
                    for other in state["pending"][1:]:
                        if (not rest and other.principal_key
                                == first.principal_key):
                            batch.append(other)
                        else:
                            rest.append(other)
                    state["pending"] = rest
                    state["active_ids"] = {
                        self._event_id(e.message)
                        for e in batch} - {""}
                try:
                    batch_result = self._run_batch(batch)
                except BaseException:
                    # Waiters already popped from pending must
                    # still be released, whatever failed.
                    for queued_entry in batch:
                        queued_entry.result = {
                            "status": "error",
                            "reply": "The queued run failed "
                                     "before it finished; send "
                                     "the task again.",
                            "profile":
                                queued_entry.principal.profile,
                            "session_id": "",
                            "denied_actions": [],
                            "queued": True,
                            "batch_size": len(batch)}
                        queued_entry.event.set()
                    raise
                for queued_entry in batch:
                    queued_entry.result = dict(
                        batch_result, queued=True)
                    queued_entry.event.set()
            return result
        except BaseException:
            with self._lock:
                state = self._chat_state.get(key)
                stranded = []
                if state is not None:
                    stranded = state["pending"]
                    state["pending"] = []
                    state["running"] = False
                    state["active_ids"] = set()
            for queued_entry in stranded:
                queued_entry.result = {
                    "status": "error",
                    "reply": "The queued run was interrupted "
                             "before it started; send the task "
                             "again.",
                    "profile": queued_entry.principal.profile,
                    "session_id": "", "denied_actions": [],
                    "queued": True, "batch_size": 0}
                queued_entry.event.set()
            raise

    def _run_batch(self, entries) -> dict:
        first = entries[0]
        principal, message = first.principal, first.message
        if len(entries) == 1:
            text = first.text
        else:
            lines = [
                "%d messages arrived while the previous run was "
                "active. Handle all of them, in order:"
                % len(entries)]
            for index, entry in enumerate(entries, 1):
                lines.append("%d. %s" % (index, entry.text))
            text = "\n".join(lines)

        def approval_callback(key, cwd, risk, reasons,
                              detail=None):
            return self._request_approval(
                principal, message, key, cwd, risk, reasons,
                detail)

        # Session continuity: pass the chat's bound session id
        # and the wake depth to runners that accept them (the
        # production runner resumes that session; older test
        # doubles keep the five-argument contract).
        bound = {}
        try:
            bound = self.store.chat_session(
                message.channel, str(message.chat_id)) or {}
        except Exception:
            bound = {}
        extra = {}
        try:
            import inspect as _inspect

            params = _inspect.signature(self.runner).parameters
            accepts_any = any(
                p.kind == _inspect.Parameter.VAR_KEYWORD
                for p in params.values())
            if accepts_any or "session_id" in params:
                extra["session_id"] = str(
                    bound.get("session_id", "") or "")
            if accepts_any or "wake_depth" in params:
                extra["wake_depth"] = max(
                    (e.wake_depth for e in entries), default=0)
        except (TypeError, ValueError):
            extra = {}
        try:
            result = self.runner(
                principal, str(message.chat_id), text,
                approval_callback,
                self.effective_tools(principal), **extra) or {}
        except Exception as exc:  # queue must never wedge
            result = {"status": "error",
                      "summary": "Run failed: %s"
                                 % redact_text(str(exc))}
        if not isinstance(result, dict):
            result = {"status": "error",
                      "summary": "Run failed: runner returned "
                                 "no result."}
        session_id = str(result.get("session_id", "") or "")
        if session_id:
            try:
                self.store.bind_chat_session(
                    message.channel, str(message.chat_id),
                    session_id, principal.profile)
            except Exception:
                pass  # binding is bookkeeping, never fatal
        summary = str(result.get("summary", "") or "").strip()
        raw_denied = result.get("denied_actions") or []
        denied = [str(item) for item in raw_denied] \
            if isinstance(raw_denied, (list, tuple)) else []
        reply_lines = []
        if summary:
            reply_lines.append(summary)
        # Presence (Stage 54): the resumed session is also open
        # on another surface; the chat reply says so. Warning
        # only, the turn already ran.
        presence_warning = str(
            result.get("presence_warning", "") or "").strip()
        if presence_warning:
            reply_lines.append(presence_warning)
        if denied:
            reply_lines.append(
                "Denied (%d): %s" % (len(denied),
                                     "; ".join(denied)))
        reply = redact_text("\n".join(reply_lines)
                            or "(no summary)")
        reply_error = ""
        try:
            self._send(message, reply)
        except Exception as exc:
            reply_error = redact_text(str(exc))
        # Remember finished ids so a late redelivery drops
        # instead of re-running.
        key = (message.channel, str(message.chat_id))
        with self._lock:
            state = self._chat_state.get(key)
            if state is not None:
                for entry in entries:
                    message_id = self._event_id(entry.message)
                    if message_id:
                        state["recent_ids"].append(message_id)
                del state["recent_ids"][
                    :-RECENT_MESSAGE_IDS_PER_CHAT]
        outcome = {"status": str(result.get("status", "finished")),
                   "reply": reply, "profile": principal.profile,
                   "session_id": session_id,
                   "presence_warning": presence_warning,
                   "denied_actions": denied,
                   "queued": False, "batch_size": len(entries),
                   "message_ids": [
                       str(e.message.message_id or "")
                       for e in entries]}
        if reply_error:
            outcome["reply_error"] = reply_error
        return outcome

    def _send(self, message: InboundMessage, text: str) -> None:
        self.send_fn(message.channel, str(message.chat_id),
                     redact_text(text))

    def _match_approval_reply(self, message: InboundMessage,
                              text: str):
        parts = text.strip().lower().split()
        if len(parts) != 2 or parts[0] not in (
                "approve", "deny", "cancel"):
            return None
        key = (message.channel, str(message.chat_id), parts[1])
        with self._lock:
            pending = self._pending.get(key)
        if pending is None:
            reply = ("No pending approval with hash %s in this "
                     "chat. Nothing was approved." % parts[1])
            self._send(message, reply)
            return {"status": "approval_unknown_hash",
                    "reply": reply, "profile": ""}
        pending.verdict = True if parts[0] == "approve" else \
            ("cancel" if parts[0] == "cancel" else False)
        pending.event.set()
        reply = "Approval %s recorded for hash %s." % (
            parts[0], parts[1])
        self._send(message, reply)
        return {"status": "approval_%s" % parts[0], "reply": reply,
                "profile": pending.profile,
                "approval_hash": parts[1]}

    def _request_approval(self, principal, message, key, cwd, risk,
                          reasons, detail=None):
        pending = PendingApproval(
            message.channel, message.chat_id, key, cwd, risk,
            reasons, principal.profile, detail)
        registry_key = (message.channel, str(message.chat_id),
                        pending.hash)
        with self._lock:
            self._pending[registry_key] = pending
        self.store.record_approval({
            "event": "approval_requested",
            "channel": message.channel,
            "chat_id": str(message.chat_id),
            "profile": principal.profile,
            "hash": pending.hash,
            "key": key, "risk": risk,
        })
        try:
            self.send_fn(message.channel, str(message.chat_id),
                         pending.prompt_text())
            answered = pending.event.wait(self.approval_timeout)
        finally:
            with self._lock:
                self._pending.pop(registry_key, None)
        if not answered:
            verdict = False
            outcome = "timeout_denied"
        elif pending.verdict == "cancel":
            verdict = "cancel"
            outcome = "cancel"
        elif pending.verdict is True:
            verdict = True
            outcome = "approved"
        else:
            verdict = False
            outcome = "denied"
        self.store.record_approval({
            "event": "approval_resolved",
            "channel": message.channel,
            "chat_id": str(message.chat_id),
            "profile": principal.profile,
            "hash": pending.hash,
            "key": key, "outcome": outcome,
        })
        return verdict

    def deliver(self, channel: str, chat_id: str, text: str) -> str:
        self.send_fn(channel, str(chat_id), redact_text(text))
        return "delivered to %s chat %s" % (channel, chat_id)


# -- Telegram adapter ---------------------------------------------------------


class TelegramError(RuntimeError):
    pass


class TelegramAdapter:
    """Bot API over urllib. Token from the environment only."""

    def __init__(self, token: str = "", api_base: str = "",
                 timeout: float = 35.0):
        self.token = token or os.environ.get(
            "STYX_TELEGRAM_TOKEN", "")
        self.api_base = (api_base or os.environ.get(
            "STYX_TELEGRAM_API_BASE", "")
            or DEFAULT_TELEGRAM_API_BASE).rstrip("/")
        self.timeout = float(timeout)
        self.offset = 0

    @property
    def configured(self) -> bool:
        return bool(self.token)

    def status(self) -> dict:
        return {
            "channel": "telegram",
            "configured": self.configured,
            "token_source": "STYX_TELEGRAM_TOKEN environment"
                            if self.configured else "not set",
            "api_base": self.api_base,
        }

    def _call(self, method: str, payload: dict) -> dict:
        if not self.token:
            raise TelegramError(
                "STYX_TELEGRAM_TOKEN is not set; the Telegram "
                "gateway cannot run. The token comes from the "
                "environment only, never a config file.")
        url = "%s/bot%s/%s" % (self.api_base, self.token, method)
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(
                    request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            # Never echo the URL: it contains the token.
            raise TelegramError(
                "Telegram %s failed with HTTP %d"
                % (method, exc.code))
        except (urllib.error.URLError, OSError) as exc:
            raise TelegramError(
                "Telegram %s failed: %s"
                % (method, redact_text(str(exc.reason
                                              if hasattr(exc, "reason")
                                              else exc))))
        try:
            data = json.loads(body)
        except ValueError:
            raise TelegramError(
                "Telegram %s returned invalid JSON" % method)
        if not data.get("ok"):
            raise TelegramError(
                "Telegram %s error: %s"
                % (method, redact_text(
                    str(data.get("description", "unknown")))))
        return data.get("result") or {}

    def send_message(self, chat_id: str, text: str) -> dict:
        # Telegram caps messages at 4096 chars; split honestly.
        chunks = [text[i:i + 4000]
                  for i in range(0, max(len(text), 1), 4000)]
        result = {}
        for chunk in chunks:
            result = self._call("sendMessage", {
                "chat_id": chat_id, "text": redact_text(chunk)})
        return result

    def poll_once(self, core: GatewayCore,
                  poll_timeout: int = 25,
                  wait: bool = False) -> list[dict]:
        """One getUpdates round; each message handled in a thread.

        Approval replies must be handled while a task thread waits
        for its approval, so messages never run on the poll thread
        and the poll loop never joins task threads: joining would
        deadlock the approval flow, because the reply arrives in a
        later poll round. wait=True joins, for tests with no
        pending approval.
        """
        updates = self._call("getUpdates", {
            "offset": self.offset,
            "timeout": int(poll_timeout),
            "allowed_updates": ["message"],
        })
        if isinstance(updates, dict):
            updates = updates.get("updates", [])
        results = []
        threads = []
        for update in updates or []:
            if not isinstance(update, dict):
                continue
            update_id = int(update.get("update_id", 0) or 0)
            if update_id >= self.offset:
                self.offset = update_id + 1
            message = update.get("message") or {}
            text = str(message.get("text", "") or "")
            if not text:
                continue
            sender = message.get("from") or {}
            chat = message.get("chat") or {}
            inbound = InboundMessage(
                channel="telegram",
                platform_user_id=str(sender.get("id", "")),
                chat_id=str(chat.get("id", "")),
                text=text,
                platform_username=str(sender.get("username", "")
                                      or ""),
                message_id=str(message.get("message_id", "")))
            thread = threading.Thread(
                target=lambda m=inbound: results.append(
                    core.handle_message(m)),
                daemon=True)
            thread.start()
            threads.append(thread)
        if wait:
            for thread in threads:
                thread.join()
        return results

    def run(self, core: GatewayCore, max_rounds: int | None = None,
            poll_timeout: int = 25) -> int:
        if not self.configured:
            raise TelegramError(
                "STYX_TELEGRAM_TOKEN is not set; refusing to start "
                "the Telegram gateway")
        rounds = 0
        while max_rounds is None or rounds < max_rounds:
            self.poll_once(core, poll_timeout=poll_timeout)
            rounds += 1
        return rounds


# -- Discord adapter ------------------------------------------------------------


class DiscordError(RuntimeError):
    def __init__(self, message: str, retry_after: float = 0.0):
        super().__init__(message)
        self.retry_after = float(retry_after or 0.0)


class DiscordAdapter:
    """Discord bot over the REST API with stdlib urllib.

    Receiving polls the configured channels
    (``STYX_DISCORD_CHANNELS``, comma-separated channel ids) with
    ``GET /channels/{id}/messages?after=<snowflake>`` instead of
    holding a gateway websocket: no third-party websocket stack in
    the stdlib core, and polling keeps the same approval-reply
    threading model as Telegram. The trade-off is latency bounded
    by the poll interval, stated plainly rather than hidden. The
    bot needs the Message Content privileged intent enabled in the
    Discord developer portal, or message text arrives empty and is
    skipped. The token comes from ``STYX_DISCORD_TOKEN`` only,
    is sent as an ``Authorization: Bot`` header, and never appears
    in URLs, state, or errors. ``STYX_DISCORD_API_BASE`` can point
    at a local stub server for tests.

    First poll per channel seeds the cursor at the newest message
    and processes nothing, so starting the gateway never replays
    channel history (old approval replies included) as new tasks.
    """

    def __init__(self, token: str = "", api_base: str = "",
                 channels=None, timeout: float = 35.0,
                 cursors: dict | None = None, sleep_fn=None):
        self.token = token or os.environ.get(
            "STYX_DISCORD_TOKEN", "")
        self.api_base = (api_base or os.environ.get(
            "STYX_DISCORD_API_BASE", "")
            or DEFAULT_DISCORD_API_BASE).rstrip("/")
        if channels is None:
            channels = os.environ.get(
                "STYX_DISCORD_CHANNELS", "").split(",")
        self.channels = [str(c).strip() for c in channels
                         if str(c).strip()]
        self.timeout = float(timeout)
        self.cursors: dict[str, str] = dict(cursors or {})
        self._sleep = sleep_fn or time.sleep

    @property
    def configured(self) -> bool:
        return bool(self.token and self.channels)

    def status(self) -> dict:
        return {
            "channel": "discord",
            "configured": self.configured,
            "token_source": "STYX_DISCORD_TOKEN environment"
                            if self.token else "not set",
            "channels": list(self.channels),
            "api_base": self.api_base,
            "receive": "REST polling of configured channels; "
                       "needs the Message Content intent",
        }

    def _call(self, method: str, path: str,
              payload: dict | None = None):
        if not self.token:
            raise DiscordError(
                "STYX_DISCORD_TOKEN is not set; the Discord "
                "gateway cannot run. The token comes from the "
                "environment only, never a config file.")
        request = urllib.request.Request(
            self.api_base + path,
            data=(json.dumps(payload).encode("utf-8")
                  if payload is not None else None),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bot " + self.token,
                     "User-Agent": "StyxHarness (gateway)"},
            method=method)
        try:
            with urllib.request.urlopen(
                    request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            retry_after = 0.0
            detail = ""
            try:
                data = json.loads(
                    exc.read().decode("utf-8", "replace"))
                retry_after = float(data.get("retry_after") or 0)
                detail = str(data.get("message", "") or "")
            except Exception:
                pass
            raise DiscordError(
                "Discord %s %s failed with HTTP %d%s"
                % (method, path.split("?")[0], exc.code,
                   (": " + redact_text(detail)) if detail else ""),
                retry_after=retry_after)
        except (urllib.error.URLError, OSError) as exc:
            raise DiscordError(
                "Discord %s %s failed: %s"
                % (method, path.split("?")[0], redact_text(str(
                    exc.reason if hasattr(exc, "reason") else exc))))
        if not body.strip():
            return {}
        try:
            return json.loads(body)
        except ValueError:
            raise DiscordError(
                "Discord %s %s returned invalid JSON"
                % (method, path.split("?")[0]))

    def send_message(self, chat_id: str, text: str) -> dict:
        # Discord caps messages at 2000 chars; split honestly.
        chunks = [text[i:i + 1900]
                  for i in range(0, max(len(text), 1), 1900)]
        result = {}
        for chunk in chunks:
            result = self._call(
                "POST", "/channels/%s/messages" % chat_id,
                {"content": redact_text(chunk)})
        return result if isinstance(result, dict) else {}

    def poll_once(self, core: GatewayCore,
                  wait: bool = False) -> list[dict]:
        """One polling round over every configured channel.

        Messages run on threads for the same reason as Telegram:
        an approval reply arrives in a later round while the task
        thread waits, so the poll loop must not join task threads.
        """
        if not self.channels:
            raise DiscordError(
                "STYX_DISCORD_CHANNELS is not set; name at least "
                "one channel id for the Discord gateway to poll.")
        results = []
        threads = []
        for channel_id in self.channels:
            cursor = self.cursors.get(channel_id, "")
            query = "?limit=50" + (
                "&after=" + cursor if cursor else "")
            messages = self._call(
                "GET", "/channels/%s/messages%s"
                % (channel_id, query))
            if not isinstance(messages, list):
                messages = []
            # Discord returns newest first; handle oldest first.
            messages = sorted(
                (m for m in messages if isinstance(m, dict)),
                key=lambda m: int(m.get("id", 0) or 0))
            if messages:
                self.cursors[channel_id] = str(
                    messages[-1].get("id", "") or cursor)
            if not cursor:
                # Seed round: never replay history as new tasks.
                continue
            for message in messages:
                author = message.get("author") or {}
                if author.get("bot"):
                    continue
                text = str(message.get("content", "") or "")
                if not text:
                    continue
                inbound = InboundMessage(
                    channel="discord",
                    platform_user_id=str(author.get("id", "")),
                    chat_id=str(message.get("channel_id", "")
                                or channel_id),
                    text=text,
                    platform_username=str(
                        author.get("username", "") or ""),
                    message_id=str(message.get("id", "")))
                thread = threading.Thread(
                    target=lambda m=inbound: results.append(
                        core.handle_message(m)),
                    daemon=True)
                thread.start()
                threads.append(thread)
        if wait:
            for thread in threads:
                thread.join()
        return results

    def run(self, core: GatewayCore, max_rounds: int | None = None,
            poll_interval: float = 2.0) -> int:
        if not self.token:
            raise DiscordError(
                "STYX_DISCORD_TOKEN is not set; refusing to start "
                "the Discord gateway")
        if not self.channels:
            raise DiscordError(
                "STYX_DISCORD_CHANNELS is not set; refusing to "
                "start the Discord gateway with no channels")
        rounds = 0
        while max_rounds is None or rounds < max_rounds:
            try:
                self.poll_once(core)
            except DiscordError as exc:
                if exc.retry_after <= 0:
                    raise
                # Rate limited: wait the server-stated delay
                # (capped) and keep polling.
                self._sleep(min(exc.retry_after, 60.0))
            rounds += 1
            if max_rounds is None or rounds < max_rounds:
                self._sleep(float(poll_interval))
        return rounds


# -- Slack adapter --------------------------------------------------------------


class SlackError(RuntimeError):
    def __init__(self, message: str, retry_after: float = 0.0):
        super().__init__(message)
        self.retry_after = float(retry_after or 0.0)


def _slack_ts_key(ts) -> Decimal:
    """Sort key for a Slack ts; Decimal keeps microsecond order
    exact where float would blur close timestamps."""
    try:
        return Decimal(str(ts))
    except InvalidOperation:
        return Decimal(0)


class SlackAdapter:
    """Slack bot over the Web API with stdlib urllib.

    Receiving polls the configured channels
    (``STYX_SLACK_CHANNELS``, comma-separated channel ids) with
    ``conversations.history`` instead of holding a Socket Mode
    websocket or receiving Events API callbacks: no third-party
    websocket stack and no public endpoint in the stdlib core,
    and polling keeps the same approval-reply threading model
    as Telegram and Discord. The trade-offs are latency bounded
    by the poll interval and Slack's Web API rate limits (a 429
    backs off for the server-stated Retry-After), stated plainly
    rather than hidden. Only top-level channel messages are
    polled; thread replies (conversations.replies) are not.
    The bot token comes from
    ``STYX_SLACK_TOKEN`` only, is sent as an ``Authorization:
    Bearer`` header, and never appears in URLs, state, or
    errors. ``STYX_SLACK_API_BASE`` can point at a local stub
    server for tests; the default is https://slack.com/api.

    First poll per channel seeds the cursor at the newest
    message and processes nothing, so starting the gateway never
    replays channel history (old approval replies included) as
    new tasks. The bot's own user id is resolved once via
    ``auth.test`` and cached, so its own posts are never
    treated as inbound tasks.
    """

    def __init__(self, token: str = "", api_base: str = "",
                 channels=None, timeout: float = 35.0,
                 cursors: dict | None = None, sleep_fn=None):
        self.token = token or os.environ.get(
            "STYX_SLACK_TOKEN", "")
        self.api_base = (api_base or os.environ.get(
            "STYX_SLACK_API_BASE", "")
            or DEFAULT_SLACK_API_BASE).rstrip("/")
        if channels is None:
            channels = os.environ.get(
                "STYX_SLACK_CHANNELS", "").split(",")
        self.channels = [str(c).strip() for c in channels
                         if str(c).strip()]
        self.timeout = float(timeout)
        self.cursors: dict[str, str] = dict(cursors or {})
        self.bot_user_id = ""
        self._sleep = sleep_fn or time.sleep

    @property
    def configured(self) -> bool:
        return bool(self.token and self.channels)

    def status(self) -> dict:
        return {
            "channel": "slack",
            "configured": self.configured,
            "token_source": "STYX_SLACK_TOKEN environment"
                            if self.token else "not set",
            "channels": list(self.channels),
            "api_base": self.api_base,
            "receive": "REST polling of configured channels "
                       "(conversations.history); no Socket Mode "
                       "or Events API connection",
        }

    def _redact(self, text: str) -> str:
        # redact_text has no Slack-token pattern, so strip the
        # exact token value first, then apply the shared rules.
        if self.token:
            text = text.replace(self.token, "[REDACTED]")
        return redact_text(text)

    def _call(self, method: str, payload: dict | None = None,
              http_method: str = "POST") -> dict:
        if not self.token:
            raise SlackError(
                "STYX_SLACK_TOKEN is not set; the Slack gateway "
                "cannot run. The token comes from the "
                "environment only, never a config file.")
        url = "%s/%s" % (self.api_base, method)
        data = None
        if http_method == "GET":
            if payload:
                url += "?" + urllib.parse.urlencode(payload)
        elif payload is not None:
            data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + self.token,
                     "User-Agent": "StyxHarness (gateway)"},
            method=http_method)
        try:
            with urllib.request.urlopen(
                    request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            retry_after = 0.0
            detail = ""
            header = ""
            if exc.headers is not None:
                header = exc.headers.get("Retry-After", "") or ""
            try:
                retry_after = float(header)
            except (TypeError, ValueError):
                pass
            try:
                data = json.loads(
                    exc.read().decode("utf-8", "replace"))
                if isinstance(data, dict):
                    detail = str(data.get("error", "") or "")
                    if retry_after <= 0:
                        retry_after = float(
                            data.get("retry_after") or 0)
            except Exception:
                pass
            raise SlackError(
                "Slack %s failed with HTTP %d%s"
                % (method, exc.code,
                   (": " + self._redact(detail)) if detail else ""),
                retry_after=retry_after)
        except (urllib.error.URLError, OSError) as exc:
            raise SlackError(
                "Slack %s failed: %s"
                % (method, self._redact(str(
                    exc.reason if hasattr(exc, "reason") else exc))))
        try:
            data = json.loads(body)
        except ValueError:
            raise SlackError(
                "Slack %s returned invalid JSON" % method)
        if not isinstance(data, dict) or not data.get("ok"):
            error = ""
            retry_after = 0.0
            if isinstance(data, dict):
                error = str(data.get("error", "") or "")
                try:
                    retry_after = float(
                        data.get("retry_after") or 0)
                except (TypeError, ValueError):
                    retry_after = 0.0
            raise SlackError(
                "Slack %s error: %s"
                % (method, self._redact(error or "unknown")),
                retry_after=retry_after)
        return data

    def _own_user_id(self) -> str:
        if not self.bot_user_id:
            data = self._call("auth.test", {}, http_method="GET")
            user_id = str(data.get("user_id", "") or "")
            if not user_id:
                raise SlackError(
                    "Slack auth.test did not return a user_id; "
                    "cannot tell the bot's own messages apart")
            self.bot_user_id = user_id
        return self.bot_user_id

    def send_message(self, chat_id: str, text: str) -> dict:
        # Split long text into <=4000-char chunks honestly
        # rather than letting Slack truncate or reject it.
        chunks = [text[i:i + 4000]
                  for i in range(0, max(len(text), 1), 4000)]
        result = {}
        for chunk in chunks:
            result = self._call("chat.postMessage", {
                "channel": chat_id,
                "text": self._redact(chunk)})
        return result if isinstance(result, dict) else {}

    def poll_once(self, core: GatewayCore,
                  wait: bool = False) -> list[dict]:
        """One polling round over every configured channel.

        Messages run on threads for the same reason as Telegram:
        an approval reply arrives in a later round while the task
        thread waits, so the poll loop must not join task threads.
        """
        if not self.channels:
            raise SlackError(
                "STYX_SLACK_CHANNELS is not set; name at least "
                "one channel id for the Slack gateway to poll.")
        own_user_id = self._own_user_id()
        results = []
        threads = []
        for channel_id in self.channels:
            cursor = self.cursors.get(channel_id, "")
            payload = {"channel": channel_id, "limit": 100}
            if cursor:
                payload["oldest"] = cursor
                payload["inclusive"] = "false"
            data = self._call("conversations.history", payload,
                              http_method="GET")
            messages = data.get("messages")
            if not isinstance(messages, list):
                messages = []
            # Slack returns newest first; handle oldest first.
            messages = sorted(
                (m for m in messages if isinstance(m, dict)),
                key=lambda m: _slack_ts_key(m.get("ts", "")))
            if messages:
                # Advance past everything seen, skipped or not,
                # so nothing is reprocessed next round.
                self.cursors[channel_id] = str(
                    messages[-1].get("ts", "") or cursor)
            if not cursor:
                # Seed round: never replay history as new tasks.
                # An empty channel seeds at 0 so its first real
                # message is handled, not swallowed as history.
                if not messages:
                    self.cursors[channel_id] = "0"
                continue
            for message in messages:
                if message.get("bot_id") or \
                        message.get("subtype"):
                    continue
                user_id = str(message.get("user", "") or "")
                if not user_id or user_id == own_user_id:
                    continue
                text = str(message.get("text", "") or "")
                if not text.strip():
                    continue
                inbound = InboundMessage(
                    channel="slack",
                    platform_user_id=user_id,
                    chat_id=channel_id,
                    text=text,
                    platform_username=str(
                        message.get("username", "") or ""),
                    message_id=str(message.get("ts", "")))
                thread = threading.Thread(
                    target=lambda m=inbound: results.append(
                        core.handle_message(m)),
                    daemon=True)
                thread.start()
                threads.append(thread)
        if wait:
            for thread in threads:
                thread.join()
        return results

    def run(self, core: GatewayCore, max_rounds: int | None = None,
            poll_interval: float = 5.0) -> int:
        if not self.token:
            raise SlackError(
                "STYX_SLACK_TOKEN is not set; refusing to start "
                "the Slack gateway")
        if not self.channels:
            raise SlackError(
                "STYX_SLACK_CHANNELS is not set; refusing to "
                "start the Slack gateway with no channels")
        rounds = 0
        while max_rounds is None or rounds < max_rounds:
            try:
                self.poll_once(core)
            except SlackError as exc:
                if exc.retry_after <= 0:
                    raise
                # Rate limited: wait the server-stated delay
                # (capped) and keep polling.
                self._sleep(min(exc.retry_after, 60.0))
            rounds += 1
            if max_rounds is None or rounds < max_rounds:
                self._sleep(float(poll_interval))
        return rounds


# -- Email adapter --------------------------------------------------------------


class EmailError(RuntimeError):
    pass


def _email_body_text(message) -> str:
    """Plain-text body, quoted history and signatures stripped.

    Approval replies must arrive as exactly ``approve <hash>``;
    a mail client that quotes the prompt below the reply would
    otherwise break the exact match, so quoted lines, the
    ``On ... wrote:`` block, and the ``-- `` signature cut are
    removed before the core sees the text.
    """
    body = ""
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and \
                    "attachment" not in str(
                        part.get("Content-Disposition", "")):
                try:
                    body = part.get_content()
                except Exception:
                    payload = part.get_payload(decode=True) or b""
                    body = payload.decode("utf-8", "replace")
                break
    else:
        try:
            body = message.get_content()
            if not isinstance(body, str):
                body = ""
        except Exception:
            payload = message.get_payload(decode=True) or b""
            body = payload.decode("utf-8", "replace")
    lines = []
    for line in str(body).splitlines():
        stripped = line.strip()
        if stripped == "--" or stripped.startswith("-- "):
            break
        if re.match(r"^On .+ wrote:$", stripped):
            break
        if stripped.startswith(">"):
            continue
        lines.append(line.rstrip())
    return "\n".join(lines).strip()


class EmailAdapter:
    """Email gateway over stdlib imaplib/smtplib.

    Receiving polls one mailbox (``STYX_EMAIL_MAILBOX``,
    default INBOX) by IMAP UID instead of holding an IDLE
    connection: same poll-interval latency trade-off as the
    Discord and Slack adapters, stated plainly. The first poll
    seeds the cursor at the newest UID and processes nothing,
    so starting the gateway never replays mailbox history
    (old approval replies included) as new tasks. Own,
    auto-submitted, and DMARC-failed mail is skipped; the
    cursor still advances past it.

    Identity is the sender address, lowercased, used as both
    platform user id and chat id. A From header can be spoofed
    where the receiving provider does not enforce
    SPF/DKIM/DMARC; use a dedicated mailbox on a provider
    that does. That limit is in the docs, not hidden.

    Credentials come from the environment only:
    ``STYX_EMAIL_ADDRESS``, ``STYX_EMAIL_PASSWORD`` (an app
    password where the provider offers one),
    ``STYX_EMAIL_IMAP_HOST``, ``STYX_EMAIL_SMTP_HOST``, with
    optional ``STYX_EMAIL_USERNAME`` (defaults to the
    address), ``STYX_EMAIL_IMAP_PORT`` (993, implicit TLS),
    ``STYX_EMAIL_SMTP_PORT`` (465), and
    ``STYX_EMAIL_SMTP_TLS`` (``ssl`` default, ``starttls``,
    or ``none`` for a local stub only). The password never
    appears in state, status, or errors. ``imap_factory`` /
    ``smtp_factory`` are injectable for tests.
    """

    def __init__(self, address: str = "", password: str = "",
                 username: str = "", imap_host: str = "",
                 smtp_host: str = "", imap_port: int = 0,
                 smtp_port: int = 0, smtp_tls: str = "",
                 mailbox: str = "", timeout: float = 35.0,
                 cursor: int | None = None, sleep_fn=None,
                 imap_factory=None, smtp_factory=None):
        env = os.environ.get
        self.address = (address or env(
            "STYX_EMAIL_ADDRESS", "")).strip().lower()
        self.password = password or env("STYX_EMAIL_PASSWORD", "")
        self.username = username or env(
            "STYX_EMAIL_USERNAME", "") or self.address
        self.imap_host = imap_host or env(
            "STYX_EMAIL_IMAP_HOST", "")
        self.smtp_host = smtp_host or env(
            "STYX_EMAIL_SMTP_HOST", "")
        self.imap_port = int(imap_port or env(
            "STYX_EMAIL_IMAP_PORT", "") or 993)
        self.smtp_port = int(smtp_port or env(
            "STYX_EMAIL_SMTP_PORT", "") or 465)
        self.smtp_tls = (smtp_tls or env(
            "STYX_EMAIL_SMTP_TLS", "") or "ssl").strip().lower()
        self.mailbox = mailbox or env(
            "STYX_EMAIL_MAILBOX", "") or "INBOX"
        self.timeout = float(timeout)
        self.cursor = cursor
        self._sleep = sleep_fn or time.sleep
        self._imap_factory = imap_factory
        self._smtp_factory = smtp_factory

    @property
    def configured(self) -> bool:
        return bool(self.address and self.password
                    and self.imap_host and self.smtp_host)

    def status(self) -> dict:
        return {
            "channel": "email",
            "configured": self.configured,
            "address": self.address,
            "password_source": "STYX_EMAIL_PASSWORD environment"
                               if self.password else "not set",
            "imap": "%s:%d" % (self.imap_host, self.imap_port)
                    if self.imap_host else "not set",
            "smtp": "%s:%d (%s)" % (self.smtp_host,
                                    self.smtp_port,
                                    self.smtp_tls)
                    if self.smtp_host else "not set",
            "mailbox": self.mailbox,
            "receive": "IMAP UID polling of one mailbox; "
                       "no IDLE connection",
            "identity": "sender address; use a dedicated "
                        "mailbox on a provider enforcing "
                        "SPF/DKIM/DMARC",
        }

    def _redact(self, text: str) -> str:
        if self.password:
            text = text.replace(self.password, "[REDACTED]")
        return redact_text(text)

    def _require(self) -> None:
        missing = [name for name, value in (
            ("STYX_EMAIL_ADDRESS", self.address),
            ("STYX_EMAIL_PASSWORD", self.password),
            ("STYX_EMAIL_IMAP_HOST", self.imap_host),
            ("STYX_EMAIL_SMTP_HOST", self.smtp_host)) if not value]
        if missing:
            raise EmailError(
                "%s is not set; the email gateway cannot run. "
                "Credentials come from the environment only, "
                "never a config file." % ", ".join(missing))

    def _connect_imap(self):
        if self._imap_factory is not None:
            return self._imap_factory(self.imap_host,
                                      self.imap_port)
        return imaplib.IMAP4_SSL(self.imap_host, self.imap_port,
                                 timeout=self.timeout)

    def _connect_smtp(self):
        if self._smtp_factory is not None:
            return self._smtp_factory(self.smtp_host,
                                      self.smtp_port)
        if self.smtp_tls == "ssl":
            return smtplib.SMTP_SSL(self.smtp_host,
                                    self.smtp_port,
                                    timeout=self.timeout)
        return smtplib.SMTP(self.smtp_host, self.smtp_port,
                            timeout=self.timeout)

    def send_message(self, chat_id: str, text: str) -> dict:
        self._require()
        recipient = str(chat_id).strip().lower()
        if "@" not in recipient:
            raise EmailError(
                "email chat id must be an address, got %r"
                % recipient)
        message = email.message.EmailMessage()
        message["From"] = self.address
        message["To"] = recipient
        message["Subject"] = "Styx reply"
        message["Auto-Submitted"] = "auto-replied"
        message.set_content(self._redact(text))
        try:
            with self._connect_smtp() as smtp:
                if self.smtp_tls == "starttls":
                    smtp.starttls()
                smtp.login(self.username, self.password)
                smtp.send_message(message)
        except EmailError:
            raise
        except Exception as exc:
            raise EmailError("email send failed: %s"
                             % self._redact(str(exc)))
        return {"to": recipient}

    def poll_once(self, core: GatewayCore,
                  wait: bool = False) -> list[dict]:
        """One IMAP polling round over the mailbox.

        Messages run on threads for the same reason as the
        other adapters: an approval reply arrives in a later
        round while the task thread waits.
        """
        self._require()
        results = []
        threads = []
        try:
            imap = self._connect_imap()
            try:
                imap.login(self.username, self.password)
                status, _ = imap.select(self.mailbox,
                                        readonly=True)
                if status != "OK":
                    raise EmailError(
                        "IMAP select %s failed: %s"
                        % (self.mailbox, status))
                if self.cursor is None:
                    # Seed round: newest UID only, no replay.
                    status, data = imap.uid("search", None, "ALL")
                    uids = self._uid_list(status, data)
                    self.cursor = max(uids) if uids else 0
                    return results
                status, data = imap.uid(
                    "search", None, "UID %d:*" % (self.cursor + 1))
                uids = [u for u in self._uid_list(status, data)
                        if u > self.cursor]
                for uid in sorted(uids):
                    # Advance past everything seen, skipped or
                    # not, so nothing is reprocessed.
                    self.cursor = max(self.cursor, uid)
                    status, fetched = imap.uid(
                        "fetch", str(uid), "(RFC822)")
                    inbound = self._parse(status, fetched, uid)
                    if inbound is None:
                        continue
                    thread = threading.Thread(
                        target=lambda m=inbound: results.append(
                            core.handle_message(m)),
                        daemon=True)
                    thread.start()
                    threads.append(thread)
            finally:
                try:
                    imap.logout()
                except Exception:
                    pass
        except EmailError:
            raise
        except Exception as exc:
            raise EmailError("email poll failed: %s"
                             % self._redact(str(exc)))
        if wait:
            for thread in threads:
                thread.join()
        return results

    @staticmethod
    def _uid_list(status, data) -> list[int]:
        if status != "OK" or not data or not data[0]:
            return []
        uids = []
        for token in data[0].split():
            try:
                uids.append(int(token))
            except (TypeError, ValueError):
                continue
        return uids

    def _parse(self, status, fetched, uid: int):
        raw = b""
        if status == "OK" and fetched:
            for item in fetched:
                if isinstance(item, tuple) and len(item) > 1 \
                        and isinstance(item[1], (bytes, bytearray)):
                    raw = bytes(item[1])
                    break
        if not raw:
            return None
        message = email.message_from_bytes(
            raw, policy=email.policy.default)
        auto = str(message.get("Auto-Submitted", "") or "")
        if auto and auto.strip().lower() != "no":
            return None
        auth = str(message.get("Authentication-Results", "")
                   or "").lower()
        if "dmarc=fail" in auth.replace(" ", ""):
            return None
        _name, sender = email.utils.parseaddr(
            str(message.get("From", "") or ""))
        sender = sender.strip().lower()
        if not sender or "@" not in sender \
                or sender == self.address:
            return None
        text = _email_body_text(message)
        if not text:
            text = str(message.get("Subject", "") or "").strip()
        if not text:
            return None
        return InboundMessage(
            channel="email",
            platform_user_id=sender,
            chat_id=sender,
            text=text,
            platform_username=_name or "",
            message_id=str(message.get("Message-ID", "")
                           or uid))

    def run(self, core: GatewayCore, max_rounds: int | None = None,
            poll_interval: float = 30.0) -> int:
        self._require()
        rounds = 0
        while max_rounds is None or rounds < max_rounds:
            self.poll_once(core)
            rounds += 1
            if max_rounds is None or rounds < max_rounds:
                self._sleep(float(poll_interval))
        return rounds


# -- Signal adapter -------------------------------------------------------------


class SignalError(RuntimeError):
    pass


class SignalAdapter:
    """Signal over a local signal-cli-rest-api with stdlib urllib.

    Receiving polls ``GET /v1/receive/{number}`` on a locally
    running signal-cli-rest-api (bbernhard) instance instead of
    holding a websocket: same poll-interval latency trade-off as
    the Discord and Slack adapters, stated plainly. Sending
    posts to ``/v2/send``. The first poll seeds and discards
    whatever backlog the instance returns, so starting the
    gateway never replays history (old approval replies
    included) as new tasks; envelopes are also deduplicated
    in memory by (source, timestamp), because a receive round
    can repeat an envelope the core already handled.

    Identity is the sender's Signal UUID when present
    (``sourceUuid``), else the sender number. A direct chat id
    is the sender number (or UUID when no number is shared);
    a group chat id is ``group.<groupId>``, which is also the
    recipient form signal-cli-rest-api accepts for groups.

    Honest limit: the operator must run and register (or link)
    signal-cli themselves and keep signal-cli-rest-api up;
    Styx bundles no Signal registration, linking, or key
    material. Configuration is the environment only:
    ``STYX_SIGNAL_NUMBER`` (the registered number, required)
    and ``STYX_SIGNAL_API_BASE`` (default
    http://127.0.0.1:8080; can point at a local stub server
    for tests). The number is an identifier, not a credential,
    but errors still pass through ``redact_text``.
    """

    def __init__(self, number: str = "", api_base: str = "",
                 timeout: float = 35.0, sleep_fn=None):
        self.number = (number or os.environ.get(
            "STYX_SIGNAL_NUMBER", "")).strip()
        self.api_base = (api_base or os.environ.get(
            "STYX_SIGNAL_API_BASE", "")
            or DEFAULT_SIGNAL_API_BASE).rstrip("/")
        self.timeout = float(timeout)
        self._sleep = sleep_fn or time.sleep
        self._seeded = False
        # Insertion-ordered dedup set, pruned oldest-first so a
        # long-running gateway does not grow it without bound.
        self._seen: dict[tuple, bool] = {}

    @property
    def configured(self) -> bool:
        return bool(self.number)

    def status(self) -> dict:
        return {
            "channel": "signal",
            "configured": self.configured,
            "number": self.number,
            "number_source": "STYX_SIGNAL_NUMBER environment"
                             if self.number else "not set",
            "api_base": self.api_base,
            "receive": "polling a locally running "
                       "signal-cli-rest-api (GET /v1/receive); "
                       "the operator must run and register "
                       "signal-cli themselves; no bundled "
                       "registration",
        }

    def _require(self) -> None:
        if not self.number:
            raise SignalError(
                "STYX_SIGNAL_NUMBER is not set; the Signal "
                "gateway cannot run. Set it to the number "
                "registered with your local signal-cli-rest-api "
                "instance; it comes from the environment only, "
                "never a config file.")

    def _call(self, method: str, path: str, label: str,
              payload: dict | None = None):
        self._require()
        request = urllib.request.Request(
            self.api_base + path,
            data=(json.dumps(payload).encode("utf-8")
                  if payload is not None else None),
            headers={"Content-Type": "application/json",
                     "User-Agent": "StyxHarness (gateway)"},
            method=method)
        try:
            with urllib.request.urlopen(
                    request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                data = json.loads(
                    exc.read().decode("utf-8", "replace"))
                if isinstance(data, dict):
                    detail = str(data.get("error", "") or "")
            except Exception:
                pass
            raise SignalError(
                "Signal %s failed with HTTP %d%s"
                % (label, exc.code,
                   (": " + redact_text(detail)) if detail else ""))
        except (urllib.error.URLError, OSError) as exc:
            raise SignalError(
                "Signal %s failed: %s"
                % (label, redact_text(str(
                    exc.reason if hasattr(exc, "reason") else exc))))
        if not body.strip():
            return {}
        try:
            return json.loads(body)
        except ValueError:
            raise SignalError(
                "Signal %s returned invalid JSON" % label)

    def send_message(self, chat_id: str, text: str) -> dict:
        recipient = str(chat_id).strip()
        if not recipient:
            raise SignalError(
                "Signal send needs a recipient number, UUID, "
                "or group.<groupId>")
        # Split long text into <=4000-char chunks honestly
        # rather than sending one oversized message.
        chunks = [text[i:i + 4000]
                  for i in range(0, max(len(text), 1), 4000)]
        result = {}
        for chunk in chunks:
            result = self._call("POST", "/v2/send", "send", {
                "message": redact_text(chunk),
                "number": self.number,
                "recipients": [recipient]})
        return result if isinstance(result, dict) else {}

    def _mark_seen(self, key: tuple) -> bool:
        """True when the envelope is new, False for a repeat."""
        if key in self._seen:
            return False
        self._seen[key] = True
        while len(self._seen) > 10000:
            self._seen.pop(next(iter(self._seen)))
        return True

    def _parse(self, item) -> InboundMessage | None:
        if not isinstance(item, dict):
            return None
        envelope = item.get("envelope")
        if not isinstance(envelope, dict):
            return None
        # Sync/sent copies of our own traffic, receipts, and
        # typing indicators carry no dataMessage text.
        if envelope.get("syncMessage") or \
                envelope.get("sentMessage"):
            return None
        source = str(envelope.get("source", "") or "")
        source_number = str(
            envelope.get("sourceNumber", "") or "")
        source_uuid = str(envelope.get("sourceUuid", "") or "")
        if self.number in (source, source_number):
            return None
        data = envelope.get("dataMessage")
        if not isinstance(data, dict):
            return None
        text = str(data.get("message", "") or "")
        if not text.strip():
            return None
        platform_user_id = source_uuid or source_number or source
        if not platform_user_id:
            return None
        group = data.get("groupInfo")
        group_id = str(group.get("groupId", "") or "") \
            if isinstance(group, dict) else ""
        chat_id = ("group." + group_id) if group_id else (
            source_number or source_uuid or source)
        return InboundMessage(
            channel="signal",
            platform_user_id=platform_user_id,
            chat_id=chat_id,
            text=text,
            platform_username=str(
                envelope.get("sourceName", "") or ""),
            message_id=str(envelope.get("timestamp", "") or ""))

    def poll_once(self, core: GatewayCore,
                  wait: bool = False) -> list[dict]:
        """One receive round against signal-cli-rest-api.

        Messages run on threads for the same reason as the
        other adapters: an approval reply arrives in a later
        round while the task thread waits, so the poll loop
        must not join task threads.
        """
        self._require()
        items = self._call(
            "GET", "/v1/receive/%s" % urllib.parse.quote(
                self.number, safe=""), "receive")
        if not isinstance(items, list):
            raise SignalError(
                "Signal receive returned %s, expected a JSON "
                "list of envelopes" % type(items).__name__)
        results = []
        threads = []
        for item in items:
            envelope = item.get("envelope") \
                if isinstance(item, dict) else None
            if isinstance(envelope, dict):
                timestamp = envelope.get("timestamp")
                if timestamp:
                    source = str(
                        envelope.get("source", "")
                        or envelope.get("sourceNumber", "")
                        or envelope.get("sourceUuid", "") or "")
                    if not self._mark_seen(
                            (source, str(timestamp))):
                        continue
            if not self._seeded:
                # Seed round: discard the backlog, never replay
                # history as new tasks.
                continue
            inbound = self._parse(item)
            if inbound is None:
                continue
            thread = threading.Thread(
                target=lambda m=inbound: results.append(
                    core.handle_message(m)),
                daemon=True)
            thread.start()
            threads.append(thread)
        self._seeded = True
        if wait:
            for thread in threads:
                thread.join()
        return results

    def run(self, core: GatewayCore, max_rounds: int | None = None,
            poll_interval: float = 5.0) -> int:
        self._require()
        rounds = 0
        while max_rounds is None or rounds < max_rounds:
            self.poll_once(core)
            rounds += 1
            if max_rounds is None or rounds < max_rounds:
                self._sleep(float(poll_interval))
        return rounds


# -- WhatsApp adapter -----------------------------------------------------------


class WhatsAppError(RuntimeError):
    pass


class WhatsAppAdapter:
    """WhatsApp over Meta's official Cloud API, stdlib only.

    Sending: POST {api_base}/{graph_version}/{phone_number_id}/
    messages with a bearer token from the environment only.
    Receiving: a webhook HTTP server (loopback by default)
    that answers Meta's GET verification handshake
    (hub.mode/hub.verify_token/hub.challenge) and accepts a
    POST only when its X-Hub-Signature-256 header is the
    HMAC-SHA256 of the raw body under the app secret, checked
    in constant time before any JSON parsing. Deliveries are
    deduplicated by message id in memory because Meta retries
    a non-200 POST. The same allowlist pairing and hash-bound
    exact approvals as every other channel apply; a bare
    "yes" approves nothing.

    Honest limits, stated rather than hidden: the operator
    creates the Meta app and WhatsApp Business account and
    supplies all four environment values; Meta only calls
    public HTTPS webhook URLs, so the loopback listener needs
    the operator's tunnel or reverse proxy in front of it;
    free-form text sends only inside Meta's 24-hour customer
    service window after the user's last message, and outside
    that window Meta requires an approved template message,
    which is not implemented. This is the official business
    API: it cannot drive a personal WhatsApp number, and no
    unofficial linked-device bridge is bundled.
    """

    ENV_NAMES = ("STYX_WHATSAPP_TOKEN",
                 "STYX_WHATSAPP_PHONE_NUMBER_ID",
                 "STYX_WHATSAPP_VERIFY_TOKEN",
                 "STYX_WHATSAPP_APP_SECRET")

    def __init__(self, token: str = "", phone_number_id: str = "",
                 verify_token: str = "", app_secret: str = "",
                 api_base: str = "", graph_version: str = "",
                 webhook_host: str = "", webhook_port=None,
                 timeout: float = 35.0):
        self.token = token or os.environ.get(
            "STYX_WHATSAPP_TOKEN", "")
        self.phone_number_id = (phone_number_id or os.environ.get(
            "STYX_WHATSAPP_PHONE_NUMBER_ID", "")).strip()
        self.verify_token = verify_token or os.environ.get(
            "STYX_WHATSAPP_VERIFY_TOKEN", "")
        self.app_secret = app_secret or os.environ.get(
            "STYX_WHATSAPP_APP_SECRET", "")
        self.api_base = (api_base or os.environ.get(
            "STYX_WHATSAPP_API_BASE", "")
            or DEFAULT_WHATSAPP_API_BASE).rstrip("/")
        self.graph_version = (graph_version or os.environ.get(
            "STYX_WHATSAPP_GRAPH_VERSION", "")
            or DEFAULT_WHATSAPP_GRAPH_VERSION).strip()
        self.webhook_host = (webhook_host or os.environ.get(
            "STYX_WHATSAPP_WEBHOOK_HOST", "")
            or DEFAULT_WHATSAPP_WEBHOOK_HOST).strip()
        raw_port = webhook_port if webhook_port is not None \
            else os.environ.get("STYX_WHATSAPP_WEBHOOK_PORT", "")
        try:
            self.webhook_port = int(raw_port) if str(
                raw_port).strip() else \
                DEFAULT_WHATSAPP_WEBHOOK_PORT
        except (TypeError, ValueError):
            raise WhatsAppError(
                "STYX_WHATSAPP_WEBHOOK_PORT must be a port "
                "number, got %r" % (raw_port,))
        self.timeout = float(timeout)
        self._seen: dict[str, bool] = {}

    @property
    def can_send(self) -> bool:
        return bool(self.token and self.phone_number_id)

    @property
    def configured(self) -> bool:
        """All four values: send plus signed webhook receive."""
        return bool(self.can_send and self.verify_token
                    and self.app_secret)

    def _missing(self) -> list[str]:
        values = {"STYX_WHATSAPP_TOKEN": self.token,
                  "STYX_WHATSAPP_PHONE_NUMBER_ID":
                      self.phone_number_id,
                  "STYX_WHATSAPP_VERIFY_TOKEN": self.verify_token,
                  "STYX_WHATSAPP_APP_SECRET": self.app_secret}
        return [name for name in self.ENV_NAMES
                if not values[name]]

    def status(self) -> dict:
        missing = self._missing()
        return {
            "channel": "whatsapp",
            "configured": self.configured,
            "can_send": self.can_send,
            "env_present": {name: name not in missing
                            for name in self.ENV_NAMES},
            "api_base": self.api_base,
            "graph_version": self.graph_version,
            "webhook": "http://%s:%d/webhook (loopback by "
                       "default; Meta requires a public HTTPS "
                       "URL, so put a tunnel or reverse proxy "
                       "in front of it)"
                       % (self.webhook_host, self.webhook_port),
            "detail": (
                "official WhatsApp Business Platform Cloud "
                "API; free-form text only inside Meta's "
                "24-hour customer service window, approved "
                "templates outside it are not implemented; "
                "a personal number cannot be driven"
                if not missing else
                "not configured: set %s in the environment "
                "(official WhatsApp Business Platform Cloud "
                "API; values are never read from config files)"
                % ", ".join(missing)),
        }

    def _scrub(self, text: str) -> str:
        out = redact_text(str(text))
        for secret in (self.token, self.app_secret,
                       self.verify_token):
            if secret:
                out = out.replace(secret, "[redacted]")
        return out

    def _require_send(self) -> None:
        if not self.can_send:
            raise WhatsAppError(
                "STYX_WHATSAPP_TOKEN and "
                "STYX_WHATSAPP_PHONE_NUMBER_ID must be set "
                "in the environment to send WhatsApp "
                "messages; they are never read from a "
                "config file.")
        if not re.fullmatch(r"v\d+\.\d+", self.graph_version):
            raise WhatsAppError(
                "STYX_WHATSAPP_GRAPH_VERSION must look like "
                "v26.0, got %r" % self.graph_version)
        parsed = urllib.parse.urlparse(self.api_base)
        loopback = parsed.hostname in ("127.0.0.1", "localhost",
                                       "::1")
        if parsed.scheme != "https" and not (
                parsed.scheme == "http" and loopback):
            raise WhatsAppError(
                "refusing to send the WhatsApp token over "
                "plain HTTP to a non-loopback host (%s); use "
                "https://graph.facebook.com or a loopback "
                "stub" % self.api_base)

    def send_message(self, chat_id: str, text: str) -> dict:
        self._require_send()
        recipient = re.sub(r"[\s\-()]", "", str(chat_id).strip())
        recipient = recipient[1:] if recipient.startswith("+") \
            else recipient
        if not re.fullmatch(r"\d{7,15}", recipient):
            raise WhatsAppError(
                "WhatsApp recipient must be an international "
                "phone number (7-15 digits, optional leading "
                "+), got %r" % (chat_id,))
        # Cloud API text bodies cap at 4096 characters; split
        # honestly instead of sending one oversized message.
        chunks = [text[i:i + 4096]
                  for i in range(0, max(len(text), 1), 4096)]
        result = {}
        for chunk in chunks:
            result = self._post_message({
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": recipient,
                "type": "text",
                "text": {"preview_url": False,
                         "body": redact_text(chunk)}})
        return result

    def _post_message(self, payload: dict) -> dict:
        url = "%s/%s/%s/messages" % (
            self.api_base, self.graph_version,
            urllib.parse.quote(self.phone_number_id, safe=""))
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + self.token,
                     "User-Agent": "StyxHarness (gateway)"},
            method="POST")
        try:
            with urllib.request.urlopen(
                    request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                data = json.loads(
                    exc.read().decode("utf-8", "replace"))
                error = data.get("error") if isinstance(
                    data, dict) else None
                if isinstance(error, dict):
                    detail = str(error.get("message", "") or "")
                    code = error.get("code")
                    if code is not None:
                        detail = "%s (code %s)" % (detail, code)
            except Exception:
                pass
            raise WhatsAppError(
                "WhatsApp send failed with HTTP %d%s"
                % (exc.code,
                   (": " + self._scrub(detail)) if detail
                   else ""))
        except (urllib.error.URLError, OSError) as exc:
            raise WhatsAppError(
                "WhatsApp send failed: %s" % self._scrub(
                    exc.reason if hasattr(exc, "reason")
                    else exc))
        if not body.strip():
            return {}
        try:
            data = json.loads(body)
        except ValueError:
            raise WhatsAppError(
                "WhatsApp send returned invalid JSON")
        return data if isinstance(data, dict) else {}

    # -- webhook receive --------------------------------------------------

    def verify_challenge(self, params: dict):
        """Meta's GET handshake: echo hub.challenge or None."""
        if not self.verify_token:
            return None
        mode = str(params.get("hub.mode", "") or "")
        token = str(params.get("hub.verify_token", "") or "")
        challenge = params.get("hub.challenge")
        if mode != "subscribe" or challenge is None:
            return None
        if not hmac.compare_digest(token, self.verify_token):
            return None
        return str(challenge)

    def verify_signature(self, raw_body: bytes,
                         header: str) -> bool:
        if not self.app_secret or not header:
            return False
        expected = "sha256=" + hmac.new(
            self.app_secret.encode("utf-8"), raw_body,
            hashlib.sha256).hexdigest()
        return hmac.compare_digest(str(header).strip(), expected)

    @staticmethod
    def parse_webhook(payload: dict) -> list[InboundMessage]:
        """Cloud API webhook payload into core messages.

        Text and interactive button/list replies carry text;
        statuses (sent/delivered/read), media, and other types
        are skipped, never faked into tasks.
        """
        messages = []
        if not isinstance(payload, dict):
            return messages
        for entry in payload.get("entry", []) or []:
            if not isinstance(entry, dict):
                continue
            for change in entry.get("changes", []) or []:
                if not isinstance(change, dict):
                    continue
                value = change.get("value")
                if not isinstance(value, dict):
                    continue
                names = {}
                for contact in value.get("contacts", []) or []:
                    if isinstance(contact, dict):
                        profile = contact.get("profile") or {}
                        names[str(contact.get("wa_id", ""))] = \
                            str(profile.get("name", "") or "")
                for item in value.get("messages", []) or []:
                    if not isinstance(item, dict):
                        continue
                    sender = str(item.get("from", "") or "")
                    if not sender:
                        continue
                    text = ""
                    if isinstance(item.get("text"), dict):
                        text = str(item["text"].get("body", "")
                                   or "")
                    interactive = item.get("interactive")
                    if not text and isinstance(interactive, dict):
                        for key in ("button_reply", "list_reply"):
                            reply = interactive.get(key)
                            if isinstance(reply, dict):
                                text = str(reply.get("title", "")
                                           or reply.get("id", "")
                                           or "")
                                if text:
                                    break
                    if not text.strip():
                        continue
                    messages.append(InboundMessage(
                        channel="whatsapp",
                        platform_user_id=sender,
                        chat_id=sender,
                        text=text,
                        platform_username=names.get(sender, ""),
                        message_id=str(item.get("id", "")
                                       or "")))
        return messages

    def _mark_seen(self, message_id: str) -> bool:
        if not message_id:
            return True
        if message_id in self._seen:
            return False
        self._seen[message_id] = True
        while len(self._seen) > 10000:
            self._seen.pop(next(iter(self._seen)))
        return True

    def handle_webhook(self, core: GatewayCore, payload: dict,
                       wait: bool = False) -> list[dict]:
        """Dispatch one verified payload; dedupe Meta retries.

        Messages run on threads for the same reason as the
        polling adapters: an approval reply arrives in a
        later webhook while the task thread waits.
        """
        results = []
        threads = []
        for inbound in self.parse_webhook(payload):
            if not self._mark_seen(inbound.message_id):
                continue
            thread = threading.Thread(
                target=lambda m=inbound: results.append(
                    core.handle_message(m)),
                daemon=True)
            thread.start()
            threads.append(thread)
        if wait:
            for thread in threads:
                thread.join()
        return results

    def make_server(self, core: GatewayCore, host: str = "",
                    port=None) -> ThreadingHTTPServer:
        adapter = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "StyxWhatsAppWebhook"

            def log_message(self, *_args):
                pass  # never log query strings or bodies

            def _reply(self, code, body=b"",
                       content_type="text/plain"):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length",
                                 str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/webhook":
                    self._reply(404)
                    return
                params = {k: v[0] for k, v in
                          urllib.parse.parse_qs(
                              parsed.query).items()}
                challenge = adapter.verify_challenge(params)
                if challenge is None:
                    self._reply(403)
                    return
                self._reply(200, challenge.encode("utf-8"))

            def do_POST(self):
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/webhook":
                    self._reply(404)
                    return
                try:
                    length = int(self.headers.get(
                        "Content-Length", 0) or 0)
                except ValueError:
                    self._reply(400)
                    return
                if length < 0 or length > 1048576:
                    self._reply(413)
                    return
                raw = self.rfile.read(length) if length else b""
                if not adapter.verify_signature(
                        raw, self.headers.get(
                            "X-Hub-Signature-256", "")):
                    self._reply(401)
                    return
                try:
                    payload = json.loads(
                        raw.decode("utf-8", "replace"))
                except ValueError:
                    self._reply(400)
                    return
                # Ack first so Meta does not retry while a
                # task (or a 5-minute approval wait) runs.
                self._reply(200, b"EVENT_RECEIVED")
                adapter.handle_webhook(core, payload)

        return ThreadingHTTPServer(
            (host or self.webhook_host,
             self.webhook_port if port is None else int(port)),
            Handler)

    def run(self, core: GatewayCore, max_rounds: int | None = None,
            poll_interval: float = 5.0) -> int:
        """Serve the webhook; max_rounds caps requests (tests)."""
        if not self.configured:
            raise WhatsAppError(
                "WhatsApp gateway cannot run: set %s in the "
                "environment (official Cloud API; the webhook "
                "also needs a public HTTPS URL in front of "
                "the loopback listener)."
                % ", ".join(self._missing()))
        server = self.make_server(core)
        handled = 0
        try:
            if max_rounds is None:
                server.serve_forever(poll_interval=0.5)
            else:
                while handled < max_rounds:
                    server.handle_request()
                    handled += 1
        finally:
            server.server_close()
        return handled
