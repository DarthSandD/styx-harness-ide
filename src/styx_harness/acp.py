"""Agent Client Protocol (ACP) server over stdio.

``styx acp`` speaks newline-delimited JSON-RPC 2.0 on stdin/stdout
so ACP clients (editors such as Zed, and ACP clients for VS Code
or JetBrains) can drive Styx as their agent. The protocol shape
follows Zed's open Agent Client Protocol; this implementation is
original code written against that shape.

Stdout carries ONLY JSON-RPC messages, one per line. Every
diagnostic goes to stderr. Exact approvals are bridged to the
client with ``session/request_permission`` and fail closed: a
timeout, an error response, or a malformed reply all deny.

Prompt blocks: text and image (base64 ``data`` + ``mimeType``,
validated by magic bytes; Stage 37). The ACP session id is the
persisted Styx session id: prompts in one session continue the
same conversation (prior messages carried over, interrupted tool
batches repaired, like CLI ``sessions resume``), and
``session/load`` replays a stored session's user/agent text as
``session/update`` chunks, then continues it on the next prompt.
Honest limits: no audio or embedded context; replay is text only
(tool calls and results are not re-emitted, images replay as a
named placeholder); exact approvals never carry over between
prompts or across a load; and ``mcpServers`` sent with
``session/new``/``session/load`` are accepted but not wired
(Styx uses its own MCP configuration instead).
"""
from __future__ import annotations

import itertools
import json
import os
import sys
import threading
import uuid

from styx_harness import __version__
from styx_harness.logging.audit import redact_text

PROTOCOL_VERSION = 1

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# How long an exact approval may wait for the client before it
# fails closed. Matches the gateway approval timeout default.
DEFAULT_PERMISSION_TIMEOUT = 300.0


def _truncate(value, cap: int = 500) -> str:
    """Redacted, length-capped string for client-facing payloads."""
    text = redact_text(str(value if value is not None else ""))
    if len(text) > cap:
        return text[:cap] + "...[truncated]"
    return text


class _Session:
    """One ACP session: a workspace plus at most one live prompt."""

    __slots__ = ("id", "cwd", "runtime", "running",
                 "cancel_requested", "lock", "presence")

    def __init__(self, session_id: str, cwd: str):
        self.id = session_id
        self.cwd = cwd
        self.runtime = None
        self.running = False
        self.cancel_requested = False
        self.lock = threading.Lock()
        self.presence = None


class AcpServer:
    """ACP agent server, testable in-process.

    Inject ``stdin``/``stdout`` text streams and a
    ``config_factory(cwd) -> StyxConfig``; the CLI wires the real
    stdio streams and a factory built on ``load_config`` with the
    session cwd as workspace. ``mock_script`` is passed through to
    ``make_runtime`` exactly as ``styx run --mock-script`` does.
    """

    def __init__(self, stdin=None, stdout=None, stderr=None,
                 config_factory=None, mock_script=None,
                 permission_timeout: float = DEFAULT_PERMISSION_TIMEOUT):
        self._stdin = stdin
        self._stdout = stdout
        self._stderr = stderr
        self._config_factory = config_factory
        self._mock_script = mock_script
        self._permission_timeout = permission_timeout
        self._sessions: dict[str, _Session] = {}
        self._sessions_lock = threading.Lock()
        self._pending: dict = {}
        self._pending_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._request_counter = itertools.count(1)
        self._workers: list[threading.Thread] = []

    # -- transport ------------------------------------------------

    def _log(self, message: str) -> None:
        stream = self._stderr if self._stderr is not None else sys.stderr
        try:
            stream.write("styx acp: %s\n" % message)
            stream.flush()
        except Exception:
            pass

    def _send(self, payload: dict) -> bool:
        line = json.dumps(payload) + "\n"
        stream = self._stdout if self._stdout is not None else sys.stdout
        with self._write_lock:
            try:
                stream.write(line)
                stream.flush()
            except Exception as exc:
                self._log("stdout write failed: %s" % _truncate(exc, 200))
                return False
        return True

    def _send_result(self, request_id, result) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id,
                    "result": result})

    def _send_error(self, request_id, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": code,
                              "message": _truncate(message)}})

    def _notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method,
                    "params": params})

    def serve(self) -> int:
        """Reader loop: dispatch until stdin EOF, then wind down.

        ``session/prompt`` runs on a worker thread so this loop
        keeps processing ``session/cancel`` notifications and
        permission responses while a prompt is in flight.
        """
        stdin = self._stdin if self._stdin is not None else sys.stdin
        # readline loop, not iteration: iterating a text stream
        # readaheads and can block on Windows pipes until the
        # buffer fills or EOF, stalling the first request.
        while True:
            line = stdin.readline()
            if not line:
                break
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="replace")
            if not line.strip():
                continue
            self._handle_line(line)
        # Client closed the pipe: cancel live prompts, fail any
        # permission wait closed, and give workers a brief chance
        # to finish before returning.
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            self._cancel_session(session)
        self._fail_all_pending()
        for worker in list(self._workers):
            worker.join(timeout=2.0)
        for session in sessions:
            if session.presence is not None:
                session.presence.release()
                session.presence = None
        return 0

    def _handle_line(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self._send_error(None, PARSE_ERROR, "parse error")
            return
        if not isinstance(message, dict):
            self._send_error(None, INVALID_REQUEST,
                             "message must be a JSON object")
            return
        method = message.get("method")
        if method is None:
            # A response to one of our agent->client requests.
            if "id" in message and ("result" in message
                                    or "error" in message):
                self._resolve_pending(message)
            elif "id" in message:
                self._send_error(message.get("id"), INVALID_REQUEST,
                                 "missing method")
            return
        is_request = "id" in message
        request_id = message.get("id")
        if not isinstance(method, str):
            if is_request:
                self._send_error(request_id, INVALID_REQUEST,
                                 "method must be a string")
            return
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if is_request:
                self._send_error(request_id, INVALID_PARAMS,
                                 "params must be an object")
            return
        if method == "initialize":
            if is_request:
                self._send_result(request_id, self._initialize(params))
        elif method == "session/new":
            if is_request:
                self._session_new(request_id, params)
        elif method == "session/load":
            if is_request:
                self._session_load(request_id, params)
        elif method == "session/prompt":
            if is_request:
                self._session_prompt(request_id, params)
        elif method == "session/cancel":
            self._session_cancel(params)
            if is_request:
                self._send_result(request_id, {})
        elif is_request:
            self._send_error(request_id, METHOD_NOT_FOUND,
                             "method not found: %s" % method)
        # Unknown notifications are ignored.

    # -- agent->client requests ------------------------------------

    def _resolve_pending(self, message: dict) -> None:
        with self._pending_lock:
            entry = self._pending.pop(message.get("id"), None)
        if entry is None:
            return  # stale or unknown response id; ignore
        entry["result"] = message.get("result")
        entry["error"] = message.get("error")
        entry["event"].set()

    def _fail_all_pending(self) -> None:
        with self._pending_lock:
            entries = list(self._pending.values())
            self._pending.clear()
        for entry in entries:
            entry["error"] = {"code": INTERNAL_ERROR,
                              "message": "client disconnected"}
            entry["event"].set()

    def _request_permission(self, session_id: str, command_or_key,
                            cwd, risk, reasons, detail=None):
        """Approval bridge: ask the client, fail closed.

        Returns True (allow once), False (reject, timeout, error,
        or malformed reply), or "cancel" (client cancelled).
        """
        detail = detail if isinstance(detail, dict) else {}
        tool = str(detail.get("tool") or "")
        path = str(detail.get("path") or "")
        if tool:
            title = tool + ((" " + path) if path else "")
        else:
            title = str(command_or_key or "approval required")
        request_id = "styx-perm-%d" % next(self._request_counter)
        entry = {"event": threading.Event(), "result": None,
                 "error": None}
        with self._pending_lock:
            self._pending[request_id] = entry
        sent = self._send({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": {
                    "toolCallId": uuid.uuid4().hex,
                    "title": _truncate(title, 160),
                    "kind": "other",
                    "rawInput": {
                        "command_or_key": _truncate(
                            command_or_key, 2000),
                        "cwd": _truncate(cwd),
                        "risk": _truncate(risk, 64),
                        "reasons": [_truncate(reason)
                                    for reason in
                                    list(reasons or [])[:20]],
                        # Exact detail (cron card, diff): the
                        # client must show what is being approved,
                        # not just a key and reasons.
                        "detail": _truncate(
                            detail.get("diff"), 6000),
                    },
                },
                "options": [
                    {"optionId": "allow_once",
                     "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "reject_once",
                     "name": "Reject", "kind": "reject_once"},
                ],
            },
        })
        if not sent:
            with self._pending_lock:
                self._pending.pop(request_id, None)
            return False
        if not entry["event"].wait(self._permission_timeout):
            with self._pending_lock:
                self._pending.pop(request_id, None)
            self._log("permission request timed out; denying")
            return False
        if entry["error"] is not None:
            return False
        result = entry["result"]
        if not isinstance(result, dict):
            return False
        outcome = result.get("outcome")
        if not isinstance(outcome, dict):
            return False
        if outcome.get("outcome") == "cancelled":
            return "cancel"
        if outcome.get("outcome") == "selected" and \
                outcome.get("optionId") == "allow_once":
            return True
        return False

    # -- methods ----------------------------------------------------

    def _initialize(self, params: dict) -> dict:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {
                "loadSession": True,
                "promptCapabilities": {
                    "image": True,
                    "audio": False,
                    "embeddedContext": False,
                },
            },
            "agentInfo": {
                "name": "styx",
                "title": "Styx",
                "version": __version__,
            },
            "authMethods": [],
        }

    def _register_presence(self, session, warn: bool) -> None:
        """Session presence (Stage 54): register this editor
        session so other surfaces resuming it get the also-open
        notice. On load, a session already open elsewhere warns
        on stderr; ACP has no presence notification and none is
        invented. Never blocks the session."""
        if session.presence is not None:
            return
        try:
            from styx_harness.sessions.presence import (
                acquire, format_warnings)

            config = self._make_config(session.cwd)
            handle, warnings = acquire(
                config.data_dir, session.id, "acp")
        except Exception:
            return
        session.presence = handle
        if warn and warnings:
            self._log(format_warnings(warnings))

    def _session_new(self, request_id, params: dict) -> None:
        cwd = params.get("cwd")
        if not isinstance(cwd, str) or not cwd or \
                not os.path.isdir(cwd):
            self._send_error(
                request_id, INVALID_PARAMS,
                "cwd must be an existing directory")
            return
        # params.get("mcpServers") is accepted but not wired; Styx
        # uses its own MCP configuration. Documented in the guide.
        session = _Session(uuid.uuid4().hex, os.path.abspath(cwd))
        with self._sessions_lock:
            self._sessions[session.id] = session
        self._register_presence(session, warn=False)
        self._send_result(request_id, {"sessionId": session.id})

    @staticmethod
    def _valid_session_id(session_id) -> bool:
        # SessionManager.path_for strips unsafe characters, which
        # would alias distinct ids onto one file; require the id
        # to already be in canonical form so load can never reach
        # a record the client did not name exactly.
        return (isinstance(session_id, str)
                and 1 <= len(session_id) <= 128
                and all(c.isalnum() or c in "-_"
                        for c in session_id))

    def _load_stored_session(self, cwd: str, session_id: str,
                             config=None):
        """(record, unreadable) for session_id.

        (None, False) means no such session; (None, True) means a
        record file exists but cannot be read or does not match
        the id, which callers must not treat as a fresh session
        (that would blank the stored history).
        """
        from styx_harness.sessions.manager import SessionManager

        if config is None:
            config = self._make_config(cwd)
        try:
            record = SessionManager(config.data_dir).load(session_id)
        except FileNotFoundError:
            return None, False
        except Exception:
            return None, True
        if not isinstance(record, dict) \
                or record.get("id") != session_id:
            return None, True
        return record, False

    def _session_load(self, request_id, params: dict) -> None:
        session_id = params.get("sessionId")
        cwd = params.get("cwd")
        if not self._valid_session_id(session_id):
            self._send_error(request_id, INVALID_PARAMS,
                             "sessionId is not a valid session id")
            return
        if not isinstance(cwd, str) or not cwd or \
                not os.path.isdir(cwd):
            self._send_error(
                request_id, INVALID_PARAMS,
                "cwd must be an existing directory")
            return
        cwd = os.path.abspath(cwd)
        # params.get("mcpServers") accepted but not wired, as in
        # session/new.
        with self._sessions_lock:
            existing = self._sessions.get(session_id)
        if existing is not None:
            with existing.lock:
                busy = existing.running
            if busy:
                self._send_error(
                    request_id, INTERNAL_ERROR,
                    "a prompt is already running for this session")
                return
            if existing.cwd != cwd:
                self._send_error(
                    request_id, INVALID_PARAMS,
                    "session is already open with a different cwd")
                return
        record, unreadable = self._load_stored_session(
            cwd, session_id)
        if record is None:
            if unreadable:
                self._send_error(
                    request_id, INTERNAL_ERROR,
                    "stored session is unreadable")
            else:
                self._send_error(request_id, INVALID_PARAMS,
                                 "unknown session")
            return
        stored_cwd = record.get("acp_cwd")
        if stored_cwd and os.path.abspath(str(stored_cwd)) != cwd:
            # The conversation was built in another workspace;
            # continuing it here would mix stale instructions and
            # memory into a different tree. Records created
            # outside ACP carry no acp_cwd and may load anywhere.
            self._send_error(
                request_id, INVALID_PARAMS,
                "session was created in a different cwd")
            return
        if existing is None:
            session = _Session(session_id, cwd)
            with self._sessions_lock:
                # Another load may have registered it meanwhile.
                existing = self._sessions.setdefault(
                    session_id, session)
        with self._sessions_lock:
            loaded = self._sessions.get(session_id)
        if loaded is not None:
            self._register_presence(loaded, warn=True)
        # Replay before replying, per ACP: the client rebuilds
        # its transcript from these updates, then the load result
        # marks the session ready for the next prompt.
        self._replay_history(session_id, record.get("messages"))
        self._send_result(request_id, {})

    # Replay runs on the reader thread; cap it so a long session
    # cannot flood the client or stall cancel/permission traffic
    # for other sessions. The stored conversation itself is
    # untouched and still continues in full.
    REPLAY_CHAR_CAP = 200_000

    def _replay_history(self, session_id: str, messages) -> None:
        if not isinstance(messages, list):
            return
        sent = 0
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role == "user":
                update_type = "user_message_chunk"
            elif role == "assistant":
                update_type = "agent_message_chunk"
            else:
                # System prompts and tool results are not part of
                # the client transcript.
                continue
            text = redact_text(
                self._message_text(message.get("content")))
            if not text:
                continue
            if sent + len(text) > self.REPLAY_CHAR_CAP:
                self._notify("session/update", {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {
                            "type": "text",
                            "text": ("[history replay truncated; "
                                     "the full conversation "
                                     "still continues]")},
                    },
                })
                return
            sent += len(text)
            self._notify("session/update", {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": update_type,
                    "content": {"type": "text", "text": text},
                },
            })

    @staticmethod
    def _message_text(content) -> str:
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text" \
                    and isinstance(part.get("text"), str):
                parts.append(part["text"])
            elif part.get("type") == "image":
                from styx_harness.vision import image_placeholder

                parts.append(image_placeholder(part))
        return "\n".join(parts)

    def _session_cancel(self, params: dict) -> None:
        session_id = params.get("sessionId")
        with self._sessions_lock:
            session = self._sessions.get(session_id)
        if session is not None:
            self._cancel_session(session)

    def _cancel_session(self, session: _Session) -> None:
        with session.lock:
            session.cancel_requested = True
            runtime = session.runtime
        if runtime is not None:
            try:
                runtime.cancel()
            except Exception as exc:
                self._log("cancel failed: %s" % _truncate(exc, 200))

    def _session_prompt(self, request_id, params: dict) -> None:
        session_id = params.get("sessionId")
        with self._sessions_lock:
            session = self._sessions.get(session_id)
        if session is None:
            self._send_error(request_id, INVALID_PARAMS,
                             "unknown session")
            return
        blocks = params.get("prompt")
        if not isinstance(blocks, list):
            self._send_error(request_id, INVALID_PARAMS,
                             "prompt must be a list of content blocks")
            return
        texts = [block["text"] for block in blocks
                 if isinstance(block, dict)
                 and block.get("type") == "text"
                 and isinstance(block.get("text"), str)]
        task = "\n\n".join(texts)
        from styx_harness.vision import image_part_from_base64

        from styx_harness.vision import MAX_IMAGES_PER_TURN

        if sum(1 for block in blocks if isinstance(block, dict)
               and block.get("type") == "image") > MAX_IMAGES_PER_TURN:
            self._send_error(
                request_id, INVALID_PARAMS,
                "at most %d images per prompt" % MAX_IMAGES_PER_TURN)
            return
        images = []
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "image":
                try:
                    images.append(image_part_from_base64(
                        block.get("data", ""),
                        block.get("mimeType", "")))
                except ValueError as exc:
                    self._send_error(request_id, INVALID_PARAMS,
                                     "invalid image block: %s" % exc)
                    return
        if not task.strip() and not images:
            self._send_error(
                request_id, INVALID_PARAMS,
                "prompt has no text or image content blocks")
            return
        if not task.strip():
            task = "Describe the attached image." 
        with session.lock:
            if session.running:
                busy = True
            else:
                busy = False
                session.running = True
                session.cancel_requested = False
        if busy:
            self._send_error(
                request_id, INTERNAL_ERROR,
                "a prompt is already running for this session")
            return
        worker = threading.Thread(
            target=self._run_prompt,
            args=(session, request_id, task, images),
            name="styx-acp-prompt", daemon=True)
        self._workers.append(worker)
        worker.start()

    # -- prompt execution -------------------------------------------

    def _make_config(self, cwd: str):
        if self._config_factory is not None:
            config = self._config_factory(cwd)
        else:
            # Default: CLI defaults through load_config, with the
            # session cwd as workspace. Lazy import keeps cli.py
            # free of a top-level acp import cycle.
            from styx_harness.cli import build_parser, load_config

            args = build_parser().parse_args(["acp"])
            args.workspace = cwd
            config = load_config(args)
        if hasattr(config, "workspace"):
            config.workspace = cwd
        if getattr(config, "data_dir", ""):
            # Pin the store to an absolute path: a relative
            # data_dir would silently move if the server process
            # cwd differed between restarts, splitting sessions.
            config.data_dir = os.path.abspath(config.data_dir)
        return config

    def _emit_chunk(self, session_id: str, text: str) -> None:
        self._notify("session/update", {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            },
        })

    def _run_prompt(self, session: _Session, request_id,
                    task: str, images=None) -> None:
        runtime = None
        streamed = {"any": False}

        def on_delta(delta: str) -> None:
            if delta:
                streamed["any"] = True
                self._emit_chunk(session.id, str(delta))

        def approval_callback(command_or_key, cwd, risk, reasons,
                              detail=None):
            return self._request_permission(
                session.id, command_or_key, cwd, risk, reasons,
                detail)

        outcome = None  # ("result", dict) or ("error", code, msg)
        previous = None
        try:
            from styx_harness.cli import make_runtime

            config = self._make_config(session.cwd)
            # The ACP session id is the persisted Styx session id.
            # Continuation mirrors CLI `sessions resume` and the
            # desktop composer: load the stored record first,
            # repair any interrupted tool batch, and hand prior
            # messages to run() as the conversation this prompt
            # continues. Loaded before make_runtime so a
            # construction failure can restore the record it
            # blanks under the resumed id.
            config.session_id = session.id
            prior_messages = None
            record, unreadable = self._load_stored_session(
                session.cwd, session.id, config=config)
            if unreadable:
                raise RuntimeError(
                    "stored session record is unreadable; "
                    "refusing to overwrite its history")
            if record is not None and record.get("messages"):
                from styx_harness.sessions.manager import (
                    repair_messages)

                repaired, _repairs = repair_messages(
                    record.get("messages"))
                # A history that repairs to nothing, or carries no
                # system message, cannot continue as-is (run()
                # would skip context assembly and the system
                # prompt); start fresh under the same id instead.
                if repaired and any(
                        m.get("role") == "system"
                        for m in repaired):
                    previous = record
                    prior_messages = repaired
            try:
                runtime, _sessions, _memory = make_runtime(
                    config, task, self._mock_script,
                    interactive=False,
                    approval_callback=approval_callback)
            except Exception:
                if previous is not None:
                    try:
                        from styx_harness.sessions.manager import (
                            SessionManager)

                        SessionManager(config.data_dir).save(
                            previous)
                    except Exception:
                        pass
                raise
            if previous is not None:
                previous["status"] = "running"
                previous["last_task"] = task
                previous["turns"] = int(
                    previous.get("turns", 1) or 1) + 1
                # Exact approvals never carry over: the client
                # granted allow_once, and the stored set also
                # includes auto-approved actions. Clear it so the
                # record is not misleading during the run.
                previous["approved_hashes"] = []
                previous["acp_cwd"] = session.cwd
                runtime.session = previous
                runtime._started = True
                from styx_harness.sessions.manager import (
                    SessionManager)

                SessionManager(config.data_dir).save(previous)
            else:
                runtime.session["acp_cwd"] = session.cwd
            with session.lock:
                session.runtime = runtime
                cancel_now = session.cancel_requested
            if cancel_now:
                runtime.cancel()
            runtime.stream_callback = on_delta
            if prior_messages is not None:
                result = runtime.run(task=task,
                                     messages=prior_messages,
                                     images=images)
            else:
                result = runtime.run(images=images)
            status = result.get("status", "stopped")
            summary = str(result.get("summary", "") or "")
            if not streamed["any"] and summary:
                self._emit_chunk(session.id, summary)
            if status == "finished":
                outcome = ("result", {"stopReason": "end_turn"})
            elif session.cancel_requested or runtime.cancelled or \
                    summary == "cancelled by user":
                outcome = ("result", {"stopReason": "cancelled"})
            else:
                failures = "; ".join(
                    str(item) for item in result.get("failures", []))
                message = summary or "runtime stopped"
                if failures and failures not in message:
                    message = "%s (%s)" % (message, failures)
                outcome = ("error", INTERNAL_ERROR, message)
        except Exception as exc:
            self._log("prompt failed: %s" % _truncate(exc, 200))
            outcome = ("error", INTERNAL_ERROR,
                       "runtime failure: %s" % _truncate(exc, 400))
        # Clean up and free the session before replying, so a
        # client that sends the next prompt the moment this reply
        # arrives never sees a spurious "already running" error.
        if runtime is not None:
            for closer in (
                    lambda: runtime.close(),
                    lambda: runtime.plugins is not None
                    and runtime.plugins.stop_all(),
                    lambda: runtime.context_engine is not None
                    and runtime.context_engine.close()):
                try:
                    closer()
                except Exception:
                    pass
        with session.lock:
            session.runtime = None
            session.running = False
            session.cancel_requested = False
        if outcome[0] == "result":
            self._send_result(request_id, outcome[1])
        else:
            self._send_error(request_id, outcome[1], outcome[2])
