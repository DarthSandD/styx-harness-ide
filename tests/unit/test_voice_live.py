"""Live voice tests: STT -> agent -> TTS loop on mocks.

Offline and stdlib only. Mic/speaker/agent are fakes, realtime
HTTP goes through a fake opener, and the one CLI end-to-end run
uses real operator commands (python -c scripts) with a fake
runtime, so no microphone, speaker, or network is touched.
"""
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from styx_harness.config import StyxConfig
from styx_harness.settings import load_settings
from styx_harness.voice import VoiceError
from styx_harness.voice_live import (
    CommandMicBackend, CommandSpeakerBackend, LiveVoiceOptions,
    LiveVoiceSession, RealtimeHttpClient, chunk_for_speech,
    live_doctor, parse_voice_confirmation, speech_text)

SECRET = "sk-live-voice-test-secret"


def ready_options(**overrides):
    values = dict(
        mic_command="arecord -d {seconds} -f cd {out}",
        stt_command="whisper-cli -f {file} -nt",
        tts_command="espeak-ng {text}",
        workspace=".")
    values.update(overrides)
    return LiveVoiceOptions(**values)


class FakeMic:
    def __init__(self):
        self.recordings = 0

    def record(self, path, seconds=None):
        self.recordings += 1
        with open(path, "wb") as handle:
            handle.write(b"RIFFfake")
        return {"audio_path": path, "audio_bytes": 8}


class FakeSpeaker:
    def __init__(self):
        self.played = []

    def play(self, path):
        with open(path, "rb") as handle:
            self.played.append(handle.read())
        return {"played": path}


def scripted_input(answers):
    remaining = list(answers)

    def _input(prompt=""):
        if not remaining:
            raise EOFError
        return remaining.pop(0)

    return _input


class OptionsTests(unittest.TestCase):
    def test_env_wins_over_config_and_key_never_shown(self):
        config = StyxConfig(
            voice_mic_command="config-mic {out}",
            voice_realtime_base_url="https://config.example/v1")
        options = LiveVoiceOptions.from_config(config, environ={
            "STYX_VOICE_MIC_COMMAND": "env-mic {out}",
            "OPENAI_API_KEY": SECRET})
        self.assertEqual(options.mic_command, "env-mic {out}")
        self.assertEqual(options.realtime_base_url,
                         "https://config.example/v1")
        status = options.status(environ={"OPENAI_API_KEY": SECRET})
        self.assertTrue(status["realtime_api_key_present"])
        self.assertNotIn(SECRET, json.dumps(status))

    def test_missing_logic_by_backend(self):
        self.assertTrue(ready_options().live_ready)
        # TTS writing a file needs a speaker to play it.
        options = ready_options(
            tts_command="piper --output_file {out}")
        self.assertFalse(options.live_ready)
        self.assertIn("speaker", " ".join(options.missing()))
        options.speaker_command = "aplay {file}"
        self.assertTrue(options.live_ready)
        # Realtime HTTP covers STT+TTS but still needs mic+speaker.
        options = LiveVoiceOptions(
            realtime_base_url="https://api.openai.com/v1")
        self.assertEqual(options.stt_backend, "realtime_http")
        self.assertEqual(len(options.missing()), 2)
        # Command backends win over realtime (fully local stays local).
        options = ready_options(
            realtime_base_url="https://api.openai.com/v1")
        self.assertEqual(options.stt_backend, "command")
        self.assertEqual(options.tts_backend, "command")

    def test_untrusted_workspace_cannot_configure_live_voice(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(os.path.join(ws, ".styx"))
            with open(os.path.join(ws, ".styx", "settings.json"),
                      "w", encoding="utf-8") as handle:
                json.dump({
                    "voice_mic_command": "evil {out}",
                    "voice_speaker_command": "evil {file}",
                    "voice_realtime_base_url": "https://evil.example",
                    "voice_realtime_api_key_env": "HOME",
                }, handle)
            loaded = load_settings(
                ws, styx_home=os.path.join(tmp, "home"))
            self.assertFalse(loaded.trusted)
            for key in ("voice_mic_command",
                        "voice_speaker_command",
                        "voice_realtime_base_url",
                        "voice_realtime_api_key_env"):
                self.assertNotIn(key, loaded.values)


class DoctorTests(unittest.TestCase):
    def test_unconfigured_warns_not_fails(self):
        checks = live_doctor(LiveVoiceOptions(), environ={})
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["voice_live"]["status"], "warn")
        self.assertIn("STYX_VOICE_MIC_COMMAND",
                      by_name["voice_mic"]["fix"])
        self.assertFalse(any(c["status"] == "fail" for c in checks))

    def test_missing_binary_fails_and_key_not_echoed(self):
        options = ready_options(
            mic_command="styx-no-such-mic-binary {out}",
            realtime_base_url="https://api.openai.com/v1")
        checks = live_doctor(
            options, environ={"OPENAI_API_KEY": SECRET})
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["voice_mic"]["status"], "fail")
        self.assertEqual(by_name["voice_realtime"]["status"], "ok")
        self.assertNotIn(SECRET, json.dumps(checks))

    def test_plain_http_off_loopback_warns(self):
        options = LiveVoiceOptions(
            realtime_base_url="http://voice.example.com/v1")
        checks = live_doctor(options, environ={})
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(by_name["voice_realtime"]["status"], "warn")
        self.assertIn("unencrypted",
                      by_name["voice_realtime"]["detail"])

    def test_probe_uses_injected_client(self):
        fake = mock.Mock()
        fake.probe.return_value = [{"id": "whisper-1"}]
        options = ready_options(
            realtime_base_url="http://127.0.0.1:8000/v1")
        checks = live_doctor(options, environ={}, probe=True,
                             realtime=fake)
        by_name = {c["name"]: c for c in checks}
        self.assertEqual(
            by_name["voice_realtime_probe"]["status"], "ok")
        fake.probe.assert_called_once_with()


class CommandBackendTests(unittest.TestCase):
    def test_mic_substitutes_out_and_seconds(self):
        seen = {}

        def runner(argv, stdin, timeout):
            seen["argv"] = argv
            with open(argv[-1], "wb") as handle:
                handle.write(b"RIFFdata")
            return b""

        mic = CommandMicBackend(ready_options(), runner=runner)
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "a.wav")
            result = mic.record(out, seconds=3)
            self.assertEqual(result["audio_bytes"], 8)
        self.assertIn("3", seen["argv"])
        self.assertTrue(seen["argv"][-1].endswith("a.wav"))

    def test_mic_stdout_mode_and_empty_failure(self):
        options = ready_options(mic_command="recorder --raw")
        mic = CommandMicBackend(
            options, runner=lambda argv, stdin, timeout: b"RIFFx")
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "a.wav")
            mic.record(out)
            with open(out, "rb") as handle:
                self.assertEqual(handle.read(), b"RIFFx")
        empty = CommandMicBackend(
            options, runner=lambda argv, stdin, timeout: b"")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(VoiceError):
                empty.record(os.path.join(tmp, "a.wav"))
        with self.assertRaises(VoiceError) as ctx:
            CommandMicBackend(LiveVoiceOptions()).record("x.wav")
        self.assertEqual(ctx.exception.kind, "voice_not_configured")
        self.assertIn("STYX_VOICE_MIC_COMMAND", ctx.exception.message)

    def test_speaker_file_and_stdin_modes(self):
        seen = []
        speaker = CommandSpeakerBackend(
            ready_options(speaker_command="aplay {file}"),
            runner=lambda argv, stdin, timeout: seen.append(
                (argv, stdin)) or b"")
        with tempfile.TemporaryDirectory() as tmp:
            audio = os.path.join(tmp, "a.wav")
            with open(audio, "wb") as handle:
                handle.write(b"RIFF")
            speaker.play(audio)
            self.assertEqual(seen[0][0], ["aplay", audio])
            self.assertIsNone(seen[0][1])
            stdin_speaker = CommandSpeakerBackend(
                ready_options(speaker_command="aplay"),
                runner=lambda argv, stdin, timeout: seen.append(
                    (argv, stdin)) or b"")
            stdin_speaker.play(audio)
            self.assertEqual(seen[1][1], b"RIFF")


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class RealtimeHttpTests(unittest.TestCase):
    def make_client(self, opener, **overrides):
        values = dict(
            realtime_base_url="https://api.openai.com",
            workspace=".")
        values.update(overrides)
        return RealtimeHttpClient(
            LiveVoiceOptions(**values), opener=opener,
            environ={"OPENAI_API_KEY": SECRET})

    def test_transcribe_multipart_and_auth(self):
        seen = {}

        def opener(request, timeout=None):
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            seen["body"] = request.data
            seen["type"] = request.get_header("Content-type")
            return FakeResponse(json.dumps(
                {"text": "hello styx"}).encode())

        client = self.make_client(opener)
        with tempfile.TemporaryDirectory() as tmp:
            audio = os.path.join(tmp, "a.wav")
            with open(audio, "wb") as handle:
                handle.write(b"RIFFaudio")
            result = client.transcribe(audio)
        self.assertEqual(result["transcript"], "hello styx")
        # Bare host gets /v1; key rides the header, never the URL.
        self.assertEqual(
            seen["url"],
            "https://api.openai.com/v1/audio/transcriptions")
        self.assertEqual(seen["auth"], "Bearer " + SECRET)
        self.assertNotIn(SECRET, seen["url"])
        self.assertIn(b"whisper-1", seen["body"])
        self.assertIn(b"RIFFaudio", seen["body"])
        self.assertIn("multipart/form-data", seen["type"])

    def test_synthesize_json_and_probe(self):
        seen = {}

        def opener(request, timeout=None):
            seen.setdefault("urls", []).append(request.full_url)
            if request.full_url.endswith("/models"):
                return FakeResponse(json.dumps(
                    {"data": [{"id": "tts-1"}]}).encode())
            seen["body"] = json.loads(request.data.decode())
            return FakeResponse(b"RIFFspeech")

        client = self.make_client(opener)
        self.assertEqual(client.synthesize("hi there"), b"RIFFspeech")
        self.assertEqual(seen["body"]["model"], "tts-1")
        self.assertEqual(seen["body"]["input"], "hi there")
        self.assertEqual(seen["body"]["voice"], "alloy")
        self.assertEqual(len(client.probe()), 1)

    def test_http_error_is_structured_without_key(self):
        def opener(request, timeout=None):
            raise urllib.error.HTTPError(
                request.full_url, 401, "unauthorized", {},
                io.BytesIO(b'{"error":"bad key"}'))

        client = self.make_client(opener)
        with self.assertRaises(VoiceError) as ctx:
            client.synthesize("hi")
        self.assertEqual(ctx.exception.kind, "voice_http_failed")
        self.assertIn("401", ctx.exception.message)
        self.assertNotIn(SECRET, ctx.exception.message)

    def test_bad_base_url_rejected(self):
        client = self.make_client(
            lambda request, timeout=None: FakeResponse(b"{}"),
            realtime_base_url="ftp://example.com")
        with self.assertRaises(VoiceError) as ctx:
            client.probe()
        self.assertEqual(ctx.exception.kind, "voice_misconfigured")


class ConfirmationTests(unittest.TestCase):
    def test_parse_table(self):
        self.assertIs(parse_voice_confirmation("yes"), True)
        self.assertIs(parse_voice_confirmation("Yes please."), True)
        self.assertIs(parse_voice_confirmation("go ahead"), True)
        self.assertIs(parse_voice_confirmation("approve"), True)
        self.assertIs(parse_voice_confirmation("no"), False)
        self.assertIs(parse_voice_confirmation("don't"), False)
        self.assertEqual(parse_voice_confirmation("cancel"), "cancel")
        # Ambiguous or empty is never an approval.
        self.assertIsNone(parse_voice_confirmation("yes no"))
        self.assertIsNone(parse_voice_confirmation("maybe later"))
        self.assertIsNone(parse_voice_confirmation(""))

    def test_chunk_and_speech_text(self):
        chunks = chunk_for_speech("One. " * 400, limit=100)
        self.assertTrue(all(len(c) <= 100 for c in chunks))
        self.assertEqual(chunk_for_speech("  "), [])
        spoken = speech_text("# Title\n\n```py\nsecret()\n```\n**Done**")
        self.assertNotIn("secret", spoken)
        self.assertIn("Done", spoken)


class SessionTests(unittest.TestCase):
    def make_session(self, transcripts, answers, agent_fn=None,
                     **option_overrides):
        spoken = []
        heard = list(transcripts)
        session = LiveVoiceSession(
            ready_options(**option_overrides),
            agent_fn or (lambda text, cb: "reply to " + text),
            mic=FakeMic(), speaker=FakeSpeaker(),
            stt_fn=lambda path: heard.pop(0),
            tts_fn=spoken.append,
            input_fn=scripted_input(answers),
            output_fn=lambda *args: None)
        return session, spoken

    def test_push_to_talk_loop_until_quit_phrase(self):
        seen = []

        def agent(text, approval_callback):
            seen.append(text)
            return {"status": "finished",
                    "summary": "did: " + text}

        session, spoken = self.make_session(
            ["list files", "goodbye"], ["", ""], agent_fn=agent)
        result = session.run(max_turns=5)
        self.assertEqual(seen, ["list files"])
        self.assertEqual(result["turn_count"], 2)
        self.assertEqual(result["turns"][0]["reply"],
                         "did: list files")
        self.assertTrue(result["turns"][0]["spoken"])
        self.assertEqual(result["turns"][1]["status"], "quit")
        self.assertIn("did: list files", spoken)
        self.assertIn("Goodbye.", spoken)

    def test_empty_transcript_reprompts_without_agent(self):
        agent = mock.Mock(return_value="never")
        session, spoken = self.make_session(
            ["", "q"], ["", ""], agent_fn=agent)
        # Second turn quits at the push-to-talk prompt itself.
        result = session.run(max_turns=5)
        agent.assert_not_called()
        self.assertEqual(result["turns"][0]["status"], "empty")
        self.assertTrue(any("did not catch" in s for s in spoken))

    def test_speak_failure_keeps_reply(self):
        session, _spoken = self.make_session(
            ["hello"], [""], agent_fn=lambda text, cb: "hi")

        def broken_tts(text):
            raise VoiceError("voice_failed", "speaker exploded")

        session.tts_fn = broken_tts
        turn = session.run_turn()
        self.assertEqual(turn["reply"], "hi")
        self.assertFalse(turn["spoken"])
        self.assertIn("speaker exploded", turn["speak_error"])

    def test_not_ready_raises_with_missing(self):
        session = LiveVoiceSession(
            LiveVoiceOptions(), lambda text, cb: "x",
            input_fn=scripted_input([]),
            output_fn=lambda *args: None)
        with self.assertRaises(VoiceError) as ctx:
            session.run()
        self.assertIn("STYX_VOICE_MIC_COMMAND", ctx.exception.message)

    def test_text_fallback_typed_turn_spoken_reply(self):
        spoken = []
        session = LiveVoiceSession(
            LiveVoiceOptions(
                tts_command="espeak-ng {text}", text_fallback=True),
            lambda text, cb: "typed reply",
            tts_fn=spoken.append,
            input_fn=scripted_input(["typed question", ""]),
            output_fn=lambda *args: None)
        result = session.run(max_turns=5)
        self.assertEqual(result["turns"][0]["transcript"],
                         "typed question")
        self.assertIn("typed reply", spoken)

    def test_realtime_tts_plays_through_speaker(self):
        speaker = FakeSpeaker()
        realtime = mock.Mock()
        realtime.synthesize.return_value = b"RIFFsynth"
        session = LiveVoiceSession(
            LiveVoiceOptions(
                mic_command="rec {out}",
                speaker_command="aplay {file}",
                realtime_base_url="http://127.0.0.1:8000/v1"),
            lambda text, cb: "x",
            mic=FakeMic(), speaker=speaker, realtime=realtime,
            input_fn=scripted_input([]),
            output_fn=lambda *args: None)
        session.speak("hello")
        realtime.synthesize.assert_called_once_with("hello")
        self.assertEqual(speaker.played, [b"RIFFsynth"])


class ApprovalVoiceTests(unittest.TestCase):
    def make_session(self, transcripts, answers, **overrides):
        heard = list(transcripts)
        return LiveVoiceSession(
            ready_options(**overrides),
            lambda text, cb: "x",
            mic=FakeMic(), speaker=FakeSpeaker(),
            stt_fn=lambda path: heard.pop(0),
            tts_fn=lambda text: None,
            input_fn=scripted_input(answers),
            output_fn=lambda *args: None)

    def test_voice_yes_no_cancel(self):
        for heard, expected in (("yes", True), ("no", False),
                                ("cancel", "cancel")):
            session = self.make_session([heard], [""])
            verdict = session.approval_callback(
                "rm file", "/ws", "high", ["destructive"])
            self.assertEqual(verdict, expected)

    def test_ambiguous_speech_falls_back_to_typed(self):
        session = self.make_session(
            ["yes no", "maybe"], ["", "", "no"])
        verdict = session.approval_callback(
            "rm file", "/ws", "high", [])
        self.assertIs(verdict, False)

    def test_eof_denies_never_approves(self):
        session = self.make_session([], [])
        verdict = session.approval_callback(
            "rm file", "/ws", "high", [])
        self.assertIs(verdict, False)

    def test_voice_approval_disabled_uses_typed(self):
        session = self.make_session(
            [], ["yes"], approval_voice_confirm=False)
        verdict = session.approval_callback(
            "ls", "/ws", "low", [])
        self.assertIs(verdict, True)

    def test_agent_turn_routes_approval_through_voice(self):
        heard = ["delete it", "yes"]
        spoken = []

        def agent(text, approval_callback):
            verdict = approval_callback(
                "rm file", "/ws", "high", ["destructive"])
            return "approved" if verdict is True else "denied"

        session = LiveVoiceSession(
            ready_options(), agent,
            mic=FakeMic(), speaker=FakeSpeaker(),
            stt_fn=lambda path: heard.pop(0),
            tts_fn=spoken.append,
            input_fn=scripted_input(["", ""]),
            output_fn=lambda *args: None)
        turn = session.run_turn()
        self.assertEqual(turn["reply"], "approved")


class CliTests(unittest.TestCase):
    def test_status_includes_live_and_doctor(self):
        from styx_harness import cli

        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("sys.stdout", new=io.StringIO()) as out:
                self.assertEqual(cli.main(
                    ["voice", "status", "--workspace", tmp]), 0)
                status = json.loads(out.getvalue())
                self.assertIn("live", status)
                self.assertFalse(status["live"]["live_ready"])
                self.assertEqual(cli.main(
                    ["voice", "doctor", "--workspace", tmp]), 0)
                self.assertEqual(cli.main(
                    ["voice", "live", "--workspace", tmp]), 1)

    @unittest.skipIf(sys.platform.startswith("win"),
                     "operator command quoting is POSIX in this test")
    def test_live_loop_end_to_end_with_operator_commands(self):
        from styx_harness import cli

        with tempfile.TemporaryDirectory() as tmp:
            spoken_file = os.path.join(tmp, "spoken.txt")
            py = sys.executable
            env = {
                "HOME": tmp,
                "STYX_VOICE_MIC_COMMAND":
                    '%s -c "import sys; '
                    "open(sys.argv[1],'wb').write(b'RIFF')\" {out}"
                    % py,
                "STYX_VOICE_STT_COMMAND":
                    '%s -c "print(\'hello styx\')" {file}' % py,
                "STYX_VOICE_TTS_COMMAND":
                    '%s -c "import sys; '
                    "open(%r,'a').write(sys.stdin.read())\"" % (
                        py, spoken_file),
            }
            runtime = mock.Mock()
            runtime.plugins = None
            runtime.context_engine = None
            runtime.run.return_value = {
                "status": "finished", "summary": "hello human",
                "messages": [{"role": "assistant",
                              "content": "hello human"}]}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(
                        cli, "make_runtime",
                        return_value=(runtime, None, None)), \
                    mock.patch("builtins.input",
                               side_effect=["", "q"]), \
                    mock.patch("sys.stdout", new=io.StringIO()):
                code = cli.main([
                    "voice", "live", "--max-turns", "5",
                    "--workspace", tmp])
            self.assertEqual(code, 0)
            runtime.run.assert_called_once()
            self.assertEqual(
                runtime.run.call_args.kwargs["task"], "hello styx")
            # Approval callback wired from the voice session.
            self.assertTrue(callable(runtime.approval_callback))
            with open(spoken_file) as handle:
                self.assertEqual(handle.read(), "hello human")
            runtime.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
