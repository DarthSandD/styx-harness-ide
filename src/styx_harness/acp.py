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
validated by magic bytes; Stage 37). Honest limits: no audio or
embedded context, no ``session/load`` (sessions live
only for the life of this process and each prompt runs as a fresh
Styx task in the session workspace, so conversation history is
not carried between prompts yet), and ``mcpServers`` sent with
``session/new`` are accepted but not wired (Styx uses its own
MCP configuration instead).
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
                 "cancel_requested", "lock")

    def __init__(self, session_id: str, cwd: str):
        self.id = session_id
        self.cwd = cwd
        self.runtime = None
        self.running = False
        self.cancel_requested = False
        self.lock = threading.Lock()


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
                "loadSession": False,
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
        self._send_result(request_id, {"sessionId": session.id})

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
        try:
            from styx_harness.cli import make_runtime

            config = self._make_config(session.cwd)
            runtime, _sessions, _memory = make_runtime(
                config, task, self._mock_script, interactive=False,
                approval_callback=approval_callback)
            with session.lock:
                session.runtime = runtime
                cancel_now = session.cancel_requested
            if cancel_now:
                runtime.cancel()
            runtime.stream_callback = on_delta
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
