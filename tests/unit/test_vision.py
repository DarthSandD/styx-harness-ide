"""Stage 37 vision input.

Images attach to a user turn as canonical parts, are validated by
magic bytes with size/count caps, translate to Anthropic base64
blocks and OpenAI image_url data URLs, are stripped before
persistence (resumed sessions get an honest placeholder), and are
reachable from `styx run --image`, REPL/TUI `/image`, ACP image
prompt blocks, and the desktop task API.
"""
import base64
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.compaction import message_tokens
from styx_harness.models.anthropic import AnthropicProvider
from styx_harness.models.base import content_text
from styx_harness.models.openai_compatible import OpenAICompatibleProvider
from styx_harness.vision import (
    MAX_IMAGE_BYTES,
    image_part_from_base64,
    image_part_from_bytes,
    load_image_parts,
    strip_image_data,
    user_content,
    validate_image_parts,
)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF" + b"\x10\x00\x00\x00" + b"WEBP" + b"\x00" * 16


class VisionValidationTests(unittest.TestCase):
    def test_sniffs_supported_types_by_magic(self):
        for data, media in ((PNG, "image/png"), (JPEG, "image/jpeg"),
                            (GIF, "image/gif"), (WEBP, "image/webp")):
            part = image_part_from_bytes(data, "x.bin")
            self.assertEqual(part["media_type"], media)
            self.assertEqual(base64.b64decode(part["data"]), data)

    def test_rejects_non_image_empty_and_oversize(self):
        with self.assertRaises(ValueError):
            image_part_from_bytes(b"not an image at all........")
        with self.assertRaises(ValueError):
            image_part_from_bytes(b"")
        with self.assertRaises(ValueError):
            image_part_from_bytes(PNG + b"\x00" * MAX_IMAGE_BYTES)

    def test_declared_media_type_must_match_bytes(self):
        encoded = base64.b64encode(PNG).decode()
        self.assertEqual(
            image_part_from_base64(encoded, "image/png")["media_type"],
            "image/png")
        with self.assertRaises(ValueError):
            image_part_from_base64(encoded, "image/jpeg")
        with self.assertRaises(ValueError):
            image_part_from_base64("!!!not-base64!!!", "image/png")

    def test_load_parts_and_count_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "shot.png")
            with open(path, "wb") as handle:
                handle.write(PNG)
            parts = load_image_parts([path])
            self.assertEqual(parts[0]["name"], "shot.png")
            with self.assertRaises(ValueError):
                load_image_parts([path] * 9)
            with self.assertRaises(ValueError):
                load_image_parts([os.path.join(tmp, "missing.png")])

    def test_validate_parts_rejects_forged_shape(self):
        with self.assertRaises(ValueError):
            validate_image_parts([{"type": "text", "text": "x"}])
        with self.assertRaises(ValueError):
            validate_image_parts([{"type": "image", "data": "aGVsbG8="}])

    def test_user_content_string_without_images(self):
        self.assertEqual(user_content("hi", []), "hi")
        part = image_part_from_bytes(PNG, "a.png")
        content = user_content("look", [part])
        self.assertEqual(content[0], {"type": "text", "text": "look"})
        self.assertEqual(content[1]["type"], "image")
        self.assertIn("[image attached: a.png (image/png)]",
                      content_text(content))

    def test_strip_image_data_keeps_placeholder_metadata(self):
        part = image_part_from_bytes(PNG, "a.png")
        stripped = strip_image_data(
            [{"role": "user", "content": user_content("x", [part])}])
        image = stripped[0]["content"][1]
        self.assertNotIn("data", image)
        self.assertTrue(image["data_omitted"])
        self.assertIn("data", part)  # original untouched

    def test_token_estimate_ignores_base64_length(self):
        part = image_part_from_bytes(PNG + b"\x00" * 200000, "big.png")
        tokens = message_tokens(
            {"role": "user", "content": user_content("x", [part])})
        self.assertLess(tokens, 3000)
        self.assertGreater(tokens, 1000)


class ProviderWireTests(unittest.TestCase):
    def _messages(self, strip=False):
        part = image_part_from_bytes(PNG, "a.png")
        content = user_content("what is this?", [part])
        if strip:
            content = strip_image_data(content)
        return [{"role": "system", "content": "sys"},
                {"role": "user", "content": content}]

    def test_anthropic_image_block(self):
        provider = AnthropicProvider("claude-test")
        payload = provider._payload(self._messages(), [], False)
        blocks = payload["messages"][0]["content"]
        image = [b for b in blocks if b["type"] == "image"][0]
        self.assertEqual(image["source"]["type"], "base64")
        self.assertEqual(image["source"]["media_type"], "image/png")
        self.assertEqual(base64.b64decode(image["source"]["data"]), PNG)

    def test_anthropic_stripped_image_is_placeholder(self):
        provider = AnthropicProvider("claude-test")
        payload = provider._payload(self._messages(strip=True), [], False)
        text = json.dumps(payload)
        self.assertIn("not retained", text)
        self.assertNotIn('"type": "image"', text)

    def test_openai_image_url_data_url(self):
        provider = OpenAICompatibleProvider(
            base_url="http://127.0.0.1:9/v1", model="m")
        payload = provider._payload(self._messages(), [], False)
        parts = payload["messages"][1]["content"]
        image = [p for p in parts if p["type"] == "image_url"][0]
        self.assertTrue(image["image_url"]["url"].startswith(
            "data:image/png;base64,"))

    def test_openai_stripped_image_is_placeholder(self):
        provider = OpenAICompatibleProvider(
            base_url="http://127.0.0.1:9/v1", model="m")
        payload = provider._payload(self._messages(strip=True), [], False)
        self.assertIn("not retained", json.dumps(payload))
        self.assertNotIn("data:image", json.dumps(payload))

    def test_openai_plain_messages_pass_through(self):
        provider = OpenAICompatibleProvider(
            base_url="http://127.0.0.1:9/v1", model="m")
        messages = [{"role": "user", "content": "plain"}]
        payload = provider._payload(messages, [], False)
        self.assertEqual(payload["messages"], messages)



class SurfaceTests(unittest.TestCase):
    def test_cli_run_image_mock_and_session_stripped(self):
        import subprocess
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        env = dict(os.environ, PYTHONPATH=os.path.join(root, "src"))
        with tempfile.TemporaryDirectory() as tmp:
            image = os.path.join(tmp, "shot.png")
            with open(image, "wb") as handle:
                handle.write(PNG)
            script = os.path.join(tmp, "script.json")
            with open(script, "w", encoding="utf-8") as handle:
                json.dump([{"type": "finish",
                            "summary": "saw the image"}], handle)
            data = os.path.join(tmp, "data")
            result = subprocess.run(
                [sys.executable, "-m", "styx_harness.cli", "run",
                 "--workspace", os.path.join(tmp, "ws"),
                 "--data-dir", data, "--provider", "mock",
                 "--mock-script", script,
                 "--task", "Describe it", "--image", image],
                capture_output=True, text=True, timeout=60,
                cwd=root, env=env)
            self.assertEqual(result.returncode, 0,
                             msg=result.stdout + result.stderr)
            sessions = os.path.join(data, "sessions")
            files = [f for f in os.listdir(sessions)
                     if f.endswith(".json")]
            self.assertEqual(len(files), 1)
            with open(os.path.join(sessions, files[0]),
                      encoding="utf-8") as handle:
                saved = handle.read()
            # Name retained, base64 payload never persisted.
            self.assertIn("shot.png", saved)
            self.assertIn("data_omitted", saved)
            self.assertNotIn(base64.b64encode(PNG).decode(), saved)

    def test_cli_run_rejects_non_image(self):
        import subprocess
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        env = dict(os.environ, PYTHONPATH=os.path.join(root, "src"))
        with tempfile.TemporaryDirectory() as tmp:
            bogus = os.path.join(tmp, "x.png")
            with open(bogus, "w", encoding="utf-8") as handle:
                handle.write("not a png, just text pretending........")
            result = subprocess.run(
                [sys.executable, "-m", "styx_harness.cli", "run",
                 "--workspace", os.path.join(tmp, "ws"),
                 "--data-dir", os.path.join(tmp, "data"),
                 "--provider", "mock", "--task", "Describe it",
                 "--image", bogus],
                capture_output=True, text=True, timeout=60,
                cwd=root, env=env)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unsupported image type", result.stderr)

    def test_acp_advertises_image_capability(self):
        from styx_harness.acp import AcpServer
        import io
        server = AcpServer(stdin=io.StringIO(), stdout=io.StringIO())
        caps = server._initialize({})
        self.assertTrue(
            caps["agentCapabilities"]["promptCapabilities"]["image"])


class DesktopImageTests(unittest.TestCase):
    def test_task_start_accepts_and_rejects_images(self):
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        from unittest import mock
        from styx_harness.desktop import server as server_module
        from styx_harness.desktop.state import AppState

        env = {k: v for k, v in os.environ.items()
               if not k.startswith("STYX_")}
        with mock.patch.dict(os.environ, env, clear=True), \
                tempfile.TemporaryDirectory(
                ignore_cleanup_errors=True) as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            server_module.STATE = AppState(
                ws, os.path.join(tmp, "data"))
            httpd = ThreadingHTTPServer(
                ("127.0.0.1", 0), server_module.Handler)
            threading.Thread(target=httpd.serve_forever,
                             daemon=True).start()
            base = "http://127.0.0.1:%d/api" % httpd.server_address[1]

            def post(payload):
                req = urllib.request.Request(
                    base + "/task/start",
                    data=json.dumps(payload).encode(),
                    method="POST",
                    headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read())

            try:
                code, data = post({
                    "task": "describe", "provider": "mock",
                    "images": [{"name": "x.png",
                                "media_type": "image/png",
                                "data": base64.b64encode(
                                    b"not an image.......").decode()}]})
                self.assertEqual(code, 400, data)
                self.assertIn("invalid image", data["error"])
                code, data = post({
                    "task": "describe", "provider": "mock",
                    "images": [{"name": "shot.png",
                                "media_type": "image/png",
                                "data": base64.b64encode(PNG).decode()}]})
                self.assertEqual(code, 200, data)
                self.assertEqual(data["images"], 1)
                # Wait for the task thread so Windows can release
                # the event DB before temp cleanup.
                import time
                deadline = time.time() + 30
                while time.time() < deadline:
                    if server_module.STATE.current_task.get(
                            "status") != "running":
                        break
                    time.sleep(0.1)
            finally:
                httpd.shutdown()
                httpd.server_close()


class ReviewRegressionTests(unittest.TestCase):
    def test_compaction_summary_has_no_base64(self):
        from styx_harness.compaction import extract_summary
        part = image_part_from_bytes(PNG, "shot.png")
        summary = extract_summary([{
            "role": "user",
            "content": user_content("look at this", [part])}])
        self.assertNotIn(base64.b64encode(PNG).decode()[:40], summary)
        self.assertIn("[image attached: shot.png", summary)

    def test_stripped_image_not_charged_tokens(self):
        part = image_part_from_bytes(PNG, "a.png")
        live = message_tokens(
            {"role": "user", "content": user_content("x", [part])})
        stripped = message_tokens({"role": "user", "content":
                                   strip_image_data(
                                       user_content("x", [part]))})
        self.assertGreater(live - stripped, 1000)

    def test_name_sanitized(self):
        part = image_part_from_bytes(PNG, "x\nINJECTED.png")
        self.assertNotIn("\n", part["name"])
        long = image_part_from_bytes(PNG, "a" * 300 + ".png")
        self.assertLessEqual(len(long["name"]), 80)

    def test_oversize_encoded_rejected_before_decode(self):
        with self.assertRaises(ValueError):
            image_part_from_base64("A" * (MAX_IMAGE_BYTES * 2),
                                   "image/png")


if __name__ == "__main__":
    unittest.main()
