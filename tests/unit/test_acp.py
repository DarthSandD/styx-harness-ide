"""Stage 17 ACP server: JSON-RPC over stdio for editors.

In-process server over queue-backed streams with the mock
provider, plus one subprocess smoke test proving stdout carries
only JSON-RPC lines. Permission flow uses a write in ask mode,
which always needs exact approval (medium risk, no auto-approve).
"""
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness import __version__  # noqa: E402
from styx_harness.acp import AcpServer  # noqa: E402
from styx_harness.config import StyxConfig  # noqa: E402
from styx_harness.models.base import AssistantTurn  # noqa: E402

TEXT_SCRIPT = [{"type": "finish", "summary": "Hello from mock."}]
WRITE_SCRIPT = [
    {"tool_calls": [{"name": "write",
                     "arguments": {"path": "a.txt",
                                   "content": "hello\n"}}]},
    {"type": "finish", "summary": "Wrote a.txt."},
]


class QueueReader:
    """Blocking line iterable the test client writes into."""

    def __init__(self):
        self._queue = queue.Queue()

    def put_line(self, line):
        self._queue.put(line)

    def close(self):
        self._queue.put(None)

    def readline(self):
        item = self._queue.get()
        return "" if item is None else item

    def __iter__(self):
        while True:
            item = self.readline()
            if not item:
                return
            yield item


class QueueWriter:
    """Line-splitting sink the test client reads from."""

    def __init__(self):
        self._queue = queue.Queue()
        self._buffer = ""

    def write(self, data):
        self._buffer += data
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            if line.strip():
                self._queue.put(line)
        return len(data)

    def flush(self):
        pass

    def get_line(self, timeout):
        return self._queue.get(timeout=timeout)


class SlowProvider:
    """Blocks inside complete() until the test releases it."""

    name = "mock"

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def complete(self, messages, tools=None, on_text_delta=None):
        self.entered.set()
        self.release.wait(15)
        return AssistantTurn(text="Slow done.",
                             finish_reason="stop", model="mock")


class ExplodingProvider:
    name = "mock"

    def complete(self, messages, tools=None, on_text_delta=None):
        raise RuntimeError("provider route exploded")


class RecordingProvider:
    """Records the message list of every call; finishes at once."""

    name = "mock"

    def __init__(self):
        self.calls = []

    def complete(self, messages, tools=None, on_text_delta=None):
        self.calls.append(
            [(m.get("role"), m.get("content"))
             for m in messages if isinstance(m, dict)])
        return AssistantTurn(
            text="Answer %d." % len(self.calls),
            finish_reason="stop", model="mock")


def selected(option_id):
    return lambda params: {"outcome": {"outcome": "selected",
                                       "optionId": option_id}}


class AcpClient:
    """Minimal ACP client driving an in-process AcpServer."""

    def __init__(self, test, mock_script=None,
                 permission_responder=None, permission_timeout=10.0,
                 config_overrides=None):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.workspace = os.path.join(self.tmp.name, "ws")
        os.makedirs(self.workspace)
        self.reader = QueueReader()
        self.writer = QueueWriter()
        self.stderr = io.StringIO()
        self.messages = []
        self.permission_requests = []
        self.permission_responder = permission_responder
        tmp = self.tmp.name
        overrides = dict(config_overrides or {})

        def config_factory(cwd):
            config = StyxConfig(
                workspace=cwd,
                data_dir=os.path.join(tmp, "data"),
                provider="mock",
                permission_mode="ask",
                checkpoints=False,
                skills_enabled=False,
                mcp_enabled=False,
                plugins_enabled=False)
            config.styx_home = os.path.join(tmp, "home")
            for key, value in overrides.items():
                setattr(config, key, value)
            return config

        self.server = AcpServer(
            stdin=self.reader, stdout=self.writer,
            stderr=self.stderr, config_factory=config_factory,
            mock_script=mock_script,
            permission_timeout=permission_timeout)
        self.thread = threading.Thread(target=self.server.serve,
                                       daemon=True)
        self.thread.start()
        test.addCleanup(self.close)

    def close(self):
        self.reader.close()
        self.thread.join(timeout=10)

    def send(self, payload):
        self.reader.put_line(json.dumps(payload) + "\n")

    def send_raw(self, line):
        self.reader.put_line(line + "\n")

    def wait_for(self, predicate, timeout=20.0, description="message"):
        deadline = time.monotonic() + timeout
        while True:
            for message in self.messages:
                if predicate(message):
                    return message
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(
                    "timed out waiting for %s; got %r; stderr %r"
                    % (description, self.messages,
                       self.stderr.getvalue()))
            try:
                line = self.writer.get_line(timeout=remaining)
            except queue.Empty:
                continue
            # Every stdout line must be a JSON-RPC message.
            message = json.loads(line)
            self.messages.append(message)
            if message.get("method") == "session/request_permission":
                self.permission_requests.append(message)
                if self.permission_responder is not None:
                    result = self.permission_responder(
                        message.get("params") or {})
                    if result is not None:
                        self.send({"jsonrpc": "2.0",
                                   "id": message["id"],
                                   "result": result})

    def request(self, request_id, method, params):
        self.send({"jsonrpc": "2.0", "id": request_id,
                   "method": method, "params": params})
        return self.wait_for(
            lambda m: m.get("id") == request_id
            and "method" not in m,
            description="response to %s" % method)

    def initialize(self):
        return self.request(1, "initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": True}}})

    def new_session(self, request_id=2):
        response = self.request(request_id, "session/new", {
            "cwd": self.workspace, "mcpServers": []})
        return response["result"]["sessionId"]

    def prompt(self, request_id, session_id, text):
        return self.request(request_id, "session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": text}]})

    def chunks(self, session_id):
        return [m["params"]["update"]["content"]["text"]
                for m in self.messages
                if m.get("method") == "session/update"
                and m["params"]["sessionId"] == session_id
                and m["params"]["update"]["sessionUpdate"]
                == "agent_message_chunk"]


class TestAcpProtocol(unittest.TestCase):
    def test_initialize_shape(self):
        client = AcpClient(self, mock_script=TEXT_SCRIPT)
        response = client.initialize()
        result = response["result"]
        self.assertEqual(result["protocolVersion"], 1)
        self.assertEqual(result["agentCapabilities"], {
            "loadSession": True,
            "promptCapabilities": {"image": True, "audio": False,
                                   "embeddedContext": False}})
        self.assertEqual(result["agentInfo"], {
            "name": "styx", "title": "Styx",
            "version": __version__})
        self.assertEqual(result["authMethods"], [])

    def test_session_new_validates_cwd(self):
        client = AcpClient(self, mock_script=TEXT_SCRIPT)
        client.initialize()
        for request_id, cwd in (
                (10, os.path.join(client.workspace, "missing")),
                (11, os.path.join(client.workspace, "..", "ws")),
                (12, "")):
            if request_id == 11:
                # A file, not a directory.
                cwd = os.path.join(client.workspace, "file.txt")
                with open(cwd, "w") as handle:
                    handle.write("x")
            response = client.request(request_id, "session/new",
                                      {"cwd": cwd, "mcpServers": []})
            self.assertEqual(response["error"]["code"], -32602, cwd)
        session_id = client.new_session()
        self.assertEqual(len(session_id), 32)
        int(session_id, 16)  # uuid4 hex

    def test_prompt_text_end_turn_and_chunks(self):
        client = AcpClient(self, mock_script=TEXT_SCRIPT)
        client.initialize()
        session_id = client.new_session()
        response = client.request(3, "session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": "Say hello"},
                       {"type": "image", "mimeType": "image/png",
                        "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="},
                       {"type": "text", "text": "please"}]})
        self.assertEqual(response["result"],
                         {"stopReason": "end_turn"})
        self.assertIn("Hello from mock.",
                      "".join(client.chunks(session_id)))

    def test_prompt_no_stream_fallback_summary_chunk(self):
        client = AcpClient(self, mock_script=TEXT_SCRIPT,
                           config_overrides={"stream": False})
        client.initialize()
        session_id = client.new_session()
        response = client.prompt(3, session_id, "Say hello")
        self.assertEqual(response["result"]["stopReason"], "end_turn")
        self.assertEqual(client.chunks(session_id),
                         ["Hello from mock."])

    def test_prompt_unknown_session_and_no_text(self):
        client = AcpClient(self, mock_script=TEXT_SCRIPT)
        client.initialize()
        session_id = client.new_session()
        response = client.prompt(3, "no-such-session", "hi")
        self.assertEqual(response["error"]["code"], -32602)
        response = client.request(4, "session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "image", "data": "x"}]})
        self.assertEqual(response["error"]["code"], -32602)
        response = client.request(5, "session/prompt", {
            "sessionId": session_id, "prompt": "not-a-list"})
        self.assertEqual(response["error"]["code"], -32602)

    def test_unknown_method_and_notification_ignored(self):
        client = AcpClient(self, mock_script=TEXT_SCRIPT)
        response = client.request(7, "bogus/method",
                                  {"sessionId": "x"})
        self.assertEqual(response["error"]["code"], -32601)
        client.send({"jsonrpc": "2.0", "method": "bogus/notify",
                     "params": {}})
        # The next response must be initialize, proving the
        # unknown notification produced no reply.
        response = client.initialize()
        self.assertEqual(response["id"], 1)
        self.assertIn("result", response)

    def test_malformed_line_parse_error(self):
        client = AcpClient(self, mock_script=TEXT_SCRIPT)
        client.send_raw("this is not json {")
        response = client.wait_for(
            lambda m: m.get("id") is None and "error" in m,
            description="parse error")
        self.assertEqual(response["error"]["code"], -32700)
        # Server survives and keeps serving.
        self.assertIn("result", client.initialize())

    def test_runtime_failure_maps_to_internal_error(self):
        client = AcpClient(
            self, mock_script=ExplodingProvider(),
            config_overrides={"max_consecutive_failures": 1})
        client.initialize()
        session_id = client.new_session()
        response = client.prompt(3, session_id, "explode")
        self.assertEqual(response["error"]["code"], -32603)
        self.assertTrue(response["error"]["message"])


class TestAcpPermissions(unittest.TestCase):
    def _write_client(self, responder, timeout=10.0):
        client = AcpClient(self, mock_script=WRITE_SCRIPT,
                           permission_responder=responder,
                           permission_timeout=timeout)
        client.initialize()
        return client, client.new_session()

    def test_allow_once_executes_write(self):
        client, session_id = self._write_client(
            selected("allow_once"))
        response = client.prompt(3, session_id, "write a.txt")
        self.assertEqual(response["result"]["stopReason"], "end_turn")
        with open(os.path.join(client.workspace, "a.txt")) as handle:
            self.assertEqual(handle.read(), "hello\n")
        self.assertEqual(len(client.permission_requests), 1)
        params = client.permission_requests[0]["params"]
        self.assertEqual(params["sessionId"], session_id)
        tool_call = params["toolCall"]
        self.assertTrue(tool_call["toolCallId"])
        self.assertIn("write", tool_call["title"])
        self.assertEqual(tool_call["kind"], "other")
        self.assertIn("a.txt",
                      tool_call["rawInput"]["command_or_key"])
        self.assertTrue(tool_call["rawInput"]["risk"])
        self.assertIsInstance(tool_call["rawInput"]["reasons"], list)
        self.assertEqual(
            [(o["optionId"], o["kind"]) for o in params["options"]],
            [("allow_once", "allow_once"),
             ("reject_once", "reject_once")])

    def test_reject_once_blocks_write(self):
        client, session_id = self._write_client(
            selected("reject_once"))
        response = client.prompt(3, session_id, "write a.txt")
        self.assertEqual(response["result"]["stopReason"], "end_turn")
        self.assertFalse(os.path.exists(
            os.path.join(client.workspace, "a.txt")))
        self.assertEqual(len(client.permission_requests), 1)

    def test_cancelled_outcome_cancels_prompt(self):
        client, session_id = self._write_client(
            lambda params: {"outcome": {"outcome": "cancelled"}})
        response = client.prompt(3, session_id, "write a.txt")
        self.assertEqual(response["result"]["stopReason"],
                         "cancelled")
        self.assertFalse(os.path.exists(
            os.path.join(client.workspace, "a.txt")))

    def test_malformed_permission_response_denies(self):
        client, session_id = self._write_client(
            lambda params: {"outcome": "bogus"})
        response = client.prompt(3, session_id, "write a.txt")
        self.assertEqual(response["result"]["stopReason"], "end_turn")
        self.assertFalse(os.path.exists(
            os.path.join(client.workspace, "a.txt")))

    def test_permission_timeout_fails_closed(self):
        client, session_id = self._write_client(None, timeout=0.3)
        response = client.prompt(3, session_id, "write a.txt")
        self.assertEqual(response["result"]["stopReason"], "end_turn")
        self.assertFalse(os.path.exists(
            os.path.join(client.workspace, "a.txt")))
        self.assertEqual(len(client.permission_requests), 1)


class TestAcpCancel(unittest.TestCase):
    def test_cancel_during_slow_prompt(self):
        provider = SlowProvider()
        client = AcpClient(self, mock_script=provider)
        client.initialize()
        session_id = client.new_session()
        client.send({"jsonrpc": "2.0", "id": 3,
                     "method": "session/prompt",
                     "params": {"sessionId": session_id,
                                "prompt": [{"type": "text",
                                            "text": "slow"}]}})
        self.assertTrue(provider.entered.wait(15))
        client.send({"jsonrpc": "2.0", "method": "session/cancel",
                     "params": {"sessionId": session_id}})
        provider.release.set()
        response = client.wait_for(
            lambda m: m.get("id") == 3 and "method" not in m,
            description="cancelled prompt response")
        self.assertEqual(response["result"]["stopReason"],
                         "cancelled")

    def test_second_concurrent_prompt_rejected(self):
        provider = SlowProvider()
        client = AcpClient(self, mock_script=provider)
        client.initialize()
        session_id = client.new_session()
        client.send({"jsonrpc": "2.0", "id": 3,
                     "method": "session/prompt",
                     "params": {"sessionId": session_id,
                                "prompt": [{"type": "text",
                                            "text": "slow"}]}})
        self.assertTrue(provider.entered.wait(15))
        response = client.prompt(4, session_id, "again")
        self.assertIn("error", response)
        # First prompt is still in flight.
        self.assertFalse(any(m.get("id") == 3
                             for m in client.messages))
        client.send({"jsonrpc": "2.0", "method": "session/cancel",
                     "params": {"sessionId": session_id}})
        provider.release.set()
        response = client.wait_for(
            lambda m: m.get("id") == 3 and "method" not in m,
            description="first prompt response")
        self.assertEqual(response["result"]["stopReason"],
                         "cancelled")


class TestAcpLoadSession(unittest.TestCase):
    """Stage 40: multi-turn carry-over and session/load replay."""

    def _load(self, client, request_id, session_id, cwd=None):
        return client.request(request_id, "session/load", {
            "sessionId": session_id,
            "cwd": cwd or client.workspace, "mcpServers": []})

    def _replayed(self, client, session_id):
        return [(m["params"]["update"]["sessionUpdate"],
                 m["params"]["update"]["content"]["text"])
                for m in client.messages
                if m.get("method") == "session/update"
                and m["params"]["sessionId"] == session_id]

    def test_second_prompt_continues_conversation(self):
        provider = RecordingProvider()
        client = AcpClient(self, mock_script=provider)
        client.initialize()
        session_id = client.new_session()
        client.prompt(3, session_id, "first question")
        client.prompt(4, session_id, "second question")
        self.assertEqual(len(provider.calls), 2)
        second = provider.calls[1]
        texts = [content for _role, content in second
                 if isinstance(content, str)]
        # Prior user turn and answer are in the second call, and
        # the new prompt appears exactly once.
        self.assertIn("first question", texts)
        self.assertIn("Answer 1.", texts)
        self.assertEqual(texts.count("second question"), 1)
        # The persisted record lives under the ACP session id.
        record_path = os.path.join(
            client.tmp.name, "data", "sessions",
            session_id + ".json")
        with open(record_path) as handle:
            record = json.load(handle)
        self.assertEqual(record["id"], session_id)
        self.assertEqual(record["acp_cwd"], client.workspace)
        self.assertEqual(record["turns"], 2)

    def test_load_replays_history_then_continues(self):
        provider = RecordingProvider()
        client = AcpClient(self, mock_script=provider)
        client.initialize()
        session_id = client.new_session()
        client.prompt(3, session_id, "remember this")
        client.messages.clear()
        response = self._load(client, 4, session_id)
        self.assertEqual(response["result"], {})
        replayed = self._replayed(client, session_id)
        self.assertIn(("user_message_chunk", "remember this"),
                      replayed)
        self.assertIn(("agent_message_chunk", "Answer 1."),
                      replayed)
        # No system prompt leaks into the replay.
        self.assertFalse(any("system" in kind
                             for kind, _text in replayed))
        # The next prompt continues the loaded conversation.
        client.prompt(5, session_id, "follow up")
        texts = [content for _role, content in provider.calls[-1]
                 if isinstance(content, str)]
        self.assertIn("remember this", texts)
        self.assertEqual(texts.count("follow up"), 1)

    def test_load_in_fresh_server_process_state(self):
        # A new AcpServer over the same data dir (editor restart)
        # loads the session by id alone.
        provider = RecordingProvider()
        client = AcpClient(self, mock_script=provider)
        client.initialize()
        session_id = client.new_session()
        client.prompt(3, session_id, "before restart")
        client.close()
        client2 = AcpClient(self, mock_script=provider)
        # Point the second client at the first client's store.
        client2.tmp = client.tmp
        client2.workspace = client.workspace
        # Rebuild its server with the shared data dir.
        client2.close()
        reader, writer = QueueReader(), QueueWriter()
        tmp = client.tmp.name

        def config_factory(cwd):
            config = StyxConfig(
                workspace=cwd,
                data_dir=os.path.join(tmp, "data"),
                provider="mock", permission_mode="ask",
                checkpoints=False, skills_enabled=False,
                mcp_enabled=False, plugins_enabled=False)
            config.styx_home = os.path.join(tmp, "home")
            return config

        server = AcpServer(
            stdin=reader, stdout=writer, stderr=io.StringIO(),
            config_factory=config_factory, mock_script=provider)
        thread = threading.Thread(target=server.serve, daemon=True)
        thread.start()
        self.addCleanup(lambda: (reader.close(),
                                 thread.join(timeout=10)))
        client2.reader, client2.writer = reader, writer
        client2.server, client2.thread = server, thread
        client2.messages = []
        client2.initialize()
        response = self._load(client2, 4, session_id)
        self.assertEqual(response["result"], {})
        replayed = self._replayed(client2, session_id)
        self.assertIn(("user_message_chunk", "before restart"),
                      replayed)

    def test_load_unknown_and_invalid_ids(self):
        client = AcpClient(self, mock_script=TEXT_SCRIPT)
        client.initialize()
        response = self._load(client, 3, "0" * 32)
        self.assertEqual(response["error"]["code"], -32602)
        for request_id, bad in enumerate(
                ("../escape", "a/b", "a b", "", "x" * 129), start=4):
            response = self._load(client, request_id, bad)
            self.assertEqual(response["error"]["code"], -32602, bad)

    def test_load_rejects_different_cwd(self):
        provider = RecordingProvider()
        client = AcpClient(self, mock_script=provider)
        client.initialize()
        session_id = client.new_session()
        client.prompt(3, session_id, "here")
        other = os.path.join(client.tmp.name, "other")
        os.makedirs(other)
        response = self._load(client, 4, session_id, cwd=other)
        self.assertEqual(response["error"]["code"], -32602)

    def test_approval_reasks_on_next_turn(self):
        # allow_once in turn 1 must not silently cover turn 2:
        # the same write asks again.
        client = AcpClient(
            self, mock_script=WRITE_SCRIPT,
            permission_responder=selected("allow_once"))
        client.initialize()
        session_id = client.new_session()
        client.prompt(3, session_id, "write a.txt")
        self.assertEqual(len(client.permission_requests), 1)
        client.prompt(4, session_id, "write a.txt again")
        self.assertEqual(len(client.permission_requests), 2)


class TestAcpCli(unittest.TestCase):
    def test_acp_subcommand_registered(self):
        from styx_harness.cli import build_parser, cmd_acp

        args = build_parser().parse_args(
            ["acp", "--provider", "mock",
             "--mock-script", "script.json",
             "--permission-mode", "ask"])
        self.assertIs(args.func, cmd_acp)
        self.assertEqual(args.provider, "mock")
        self.assertEqual(args.mock_script, "script.json")
        self.assertEqual(args.permission_mode, "ask")

    def test_cli_stdio_stdout_is_protocol_only(self):
        # Absolute: the subprocess runs with cwd=tmp, so a relative
        # PYTHONPATH would not resolve (Windows CI has no installed
        # styx_harness to fall back on).
        repo = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", ".."))
        with tempfile.TemporaryDirectory() as tmp:
            workspace = os.path.join(tmp, "ws")
            os.makedirs(workspace)
            script = os.path.join(tmp, "script.json")
            with open(script, "w") as handle:
                json.dump(TEXT_SCRIPT, handle)
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith("STYX_")}
            env["PYTHONPATH"] = os.path.join(repo, "src")
            # The home dir must exist: git (checkpoint snapshots)
            # hangs on Windows when HOME/USERPROFILE points at a
            # nonexistent directory, unlike a real user home.
            os.makedirs(os.path.join(tmp, "home"))
            env["HOME"] = os.path.join(tmp, "home")
            env["USERPROFILE"] = os.path.join(tmp, "home")
            # If a prompt hangs, thread stacks land on stderr and
            # the rpc timeout assertion below reports them.
            env["STYX_ACP_TRACEBACK_AFTER"] = "15"
            proc = subprocess.Popen(
                [sys.executable, "-m", "styx_harness.cli", "acp",
                 "--provider", "mock", "--mock-script", script,
                 "--data-dir", os.path.join(tmp, "data")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, bufsize=1,
                cwd=tmp, env=env)
            lines = queue.Queue()

            def pump():
                # readline, not iteration: text-stream iteration
                # readaheads and blocks on Windows pipes.
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    lines.put(line)

            threading.Thread(target=pump, daemon=True).start()
            stderr_lines = []

            def pump_stderr():
                while True:
                    line = proc.stderr.readline()
                    if not line:
                        break
                    stderr_lines.append(line)

            threading.Thread(target=pump_stderr, daemon=True).start()
            try:
                def rpc(payload):
                    proc.stdin.write(json.dumps(payload) + "\n")
                    proc.stdin.flush()
                    seen = []
                    while True:
                        try:
                            line = lines.get(timeout=30)
                        except queue.Empty:
                            raise AssertionError(
                                "no ACP response to %s; proc poll=%s; "
                                "stderr: %s" % (
                                    payload.get("method"), proc.poll(),
                                    "".join(stderr_lines)[-2000:]))
                        message = json.loads(line)  # stdout purity
                        seen.append(message)
                        if message.get("id") == payload["id"]:
                            return message, seen

                response, _ = rpc({
                    "jsonrpc": "2.0", "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1,
                               "clientCapabilities": {}}})
                self.assertEqual(
                    response["result"]["agentInfo"]["name"], "styx")
                response, _ = rpc({
                    "jsonrpc": "2.0", "id": 2,
                    "method": "session/new",
                    "params": {"cwd": workspace, "mcpServers": []}})
                session_id = response["result"]["sessionId"]
                response, seen = rpc({
                    "jsonrpc": "2.0", "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": session_id,
                               "prompt": [{"type": "text",
                                           "text": "Say hello"}]}})
                self.assertEqual(response["result"]["stopReason"],
                                 "end_turn")
                updates = [m for m in seen
                           if m.get("method") == "session/update"]
                self.assertTrue(updates)
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=15)
                proc.stdout.close()
                proc.stderr.close()
            self.assertEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
