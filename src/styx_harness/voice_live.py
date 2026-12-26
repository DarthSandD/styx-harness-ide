"""Live voice: a push-to-talk STT -> agent -> TTS loop.

Extends the voice seam (voice.py) from one-shot speak/transcribe
to a conversation. Styx still bundles no provider and no keys:
every stage is operator-configured, by command and/or by an
OpenAI-compatible HTTP endpoint.

Stages, in loop order:

  mic      operator command records one utterance to a file
             STYX_VOICE_MIC_COMMAND="arecord -d {seconds} -f cd {out}"
             (no {out}: audio bytes are read from stdout)
  STT      STYX_VOICE_STT_COMMAND (voice.py), or realtime HTTP
  agent    any callable(text, approval_callback) -> str | dict;
             the CLI wires the real AgentRuntime, so tool use and
             exact approvals behave exactly as in `styx run`
  TTS      STYX_VOICE_TTS_COMMAND (voice.py), or realtime HTTP
  speaker  operator command plays a synthesized file
             STYX_VOICE_SPEAKER_COMMAND="aplay {file}"
             (no {file}: audio bytes arrive on stdin)
             Not needed when the TTS command speaks directly
             (no {out} placeholder).

Realtime HTTP (optional): set STYX_VOICE_REALTIME_BASE_URL to an
OpenAI-compatible base (e.g. https://api.openai.com/v1 or a local
server). Speech-to-text posts multipart to /audio/transcriptions,
text-to-speech posts JSON to /audio/speech. The key is read from
the environment variable named by
STYX_VOICE_REALTIME_API_KEY_ENV (default OPENAI_API_KEY); the
value is never stored in config, status, or doctor output. A
loopback server may need no key. Command backends win when both
are configured, so a fully local setup stays local.

Push-to-talk is the default: press Enter, speak for
record_seconds, the turn runs. --no-push-to-talk records
back-to-back. Approval requests during a turn are spoken and
answered by voice ("yes" / "no" / "cancel"); anything ambiguous
is never an approval and falls back to a typed prompt, then to
denial. Untrusted workspace settings cannot configure any of
this (settings.UNTRUSTED_BLOCKED_KEYS): mic/speaker commands and
the realtime endpoint are operator authority by design.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass

from styx_harness.voice import (
    MAX_AUDIO_BYTES, MAX_SPEAK_CHARS, CommandVoiceProvider,
    VoiceError, VoiceOptions, _argv_template)

QUIT_PHRASES = {"q", "quit", "exit", "stop", "goodbye", "bye",
                "stop listening", "end session"}
# Realtime TTS endpoints commonly cap input near 4096 chars;
# chunk well under that and under the command-provider cap.
SPEAK_CHUNK_CHARS = 800


def _truthy(value, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass
class LiveVoiceOptions:
    mic_command: str = ""
    speaker_command: str = ""
    tts_command: str = ""
    stt_command: str = ""
    realtime_base_url: str = ""
    realtime_api_key_env: str = "OPENAI_API_KEY"
    realtime_stt_model: str = "whisper-1"
    realtime_tts_model: str = "tts-1"
    realtime_tts_voice: str = "alloy"
    record_seconds: float = 8.0
    timeout_seconds: float = 120.0
    push_to_talk: bool = True
    approval_voice_confirm: bool = True
    text_fallback: bool = False
    workspace: str = "."

    @classmethod
    def from_config(cls, config, workspace: str = "",
                    environ=None) -> "LiveVoiceOptions":
        """Config fields first, operator environment on top.

        Environment wins for the live fields so an operator can
        point one shell at a local server without editing user
        settings; config already carries env for the one-shot
        TTS/STT commands, and re-reading them here is harmless.
        """
        env = os.environ if environ is None else environ

        def pick(field_name, env_name, default=""):
            raw = env.get(env_name)
            if raw:
                return raw
            value = getattr(config, field_name, None)
            return default if value is None or value == "" else value

        return cls(
            mic_command=str(pick("voice_mic_command",
                                 "STYX_VOICE_MIC_COMMAND")),
            speaker_command=str(pick(
                "voice_speaker_command",
                "STYX_VOICE_SPEAKER_COMMAND")),
            tts_command=str(pick("voice_tts_command",
                                 "STYX_VOICE_TTS_COMMAND")),
            stt_command=str(pick("voice_stt_command",
                                 "STYX_VOICE_STT_COMMAND")),
            realtime_base_url=str(pick(
                "voice_realtime_base_url",
                "STYX_VOICE_REALTIME_BASE_URL")),
            realtime_api_key_env=str(pick(
                "voice_realtime_api_key_env",
                "STYX_VOICE_REALTIME_API_KEY_ENV",
                "OPENAI_API_KEY")),
            realtime_stt_model=str(pick(
                "voice_realtime_stt_model",
                "STYX_VOICE_REALTIME_STT_MODEL", "whisper-1")),
            realtime_tts_model=str(pick(
                "voice_realtime_tts_model",
                "STYX_VOICE_REALTIME_TTS_MODEL", "tts-1")),
            realtime_tts_voice=str(pick(
                "voice_realtime_tts_voice",
                "STYX_VOICE_REALTIME_TTS_VOICE", "alloy")),
            record_seconds=max(0.5, _as_float(pick(
                "voice_record_seconds",
                "STYX_VOICE_RECORD_SECONDS", 8.0), 8.0)),
            timeout_seconds=max(1.0, _as_float(pick(
                "voice_timeout_seconds",
                "STYX_VOICE_TIMEOUT_SECONDS", 120.0), 120.0)),
            push_to_talk=_truthy(pick(
                "voice_push_to_talk", "STYX_VOICE_PUSH_TO_TALK",
                True), True),
            approval_voice_confirm=_truthy(pick(
                "voice_approval_confirm",
                "STYX_VOICE_APPROVAL_CONFIRM", True), True),
            workspace=workspace or str(
                getattr(config, "workspace", ".") or "."))

    # -- backend selection -------------------------------------
    @property
    def realtime_configured(self) -> bool:
        return bool(self.realtime_base_url.strip())

    @property
    def stt_backend(self) -> str:
        if self.stt_command.strip():
            return "command"
        if self.realtime_configured:
            return "realtime_http"
        return "none"

    @property
    def tts_backend(self) -> str:
        if self.tts_command.strip():
            return "command"
        if self.realtime_configured:
            return "realtime_http"
        return "none"

    @property
    def tts_writes_file(self) -> bool:
        return "{out}" in self.tts_command

    def missing(self) -> list:
        """What still blocks a live loop, in plain operator terms."""
        missing = []
        if not self.mic_command.strip() and not self.text_fallback:
            missing.append(
                "mic command (STYX_VOICE_MIC_COMMAND)")
        if self.stt_backend == "none" and not self.text_fallback:
            missing.append(
                "speech-to-text (STYX_VOICE_STT_COMMAND or "
                "STYX_VOICE_REALTIME_BASE_URL)")
        if self.tts_backend == "none":
            missing.append(
                "text-to-speech (STYX_VOICE_TTS_COMMAND or "
                "STYX_VOICE_REALTIME_BASE_URL)")
        elif (self.tts_backend == "realtime_http"
              or self.tts_writes_file) \
                and not self.speaker_command.strip():
            missing.append(
                "speaker command (STYX_VOICE_SPEAKER_COMMAND) "
                "to play synthesized audio")
        return missing

    @property
    def live_ready(self) -> bool:
        return not self.missing()

    def status(self, environ=None) -> dict:
        env = os.environ if environ is None else environ
        return {
            "live_ready": self.live_ready,
            "missing": self.missing(),
            "mic_configured": bool(self.mic_command.strip()),
            "speaker_configured": bool(
                self.speaker_command.strip()),
            "stt_backend": self.stt_backend,
            "tts_backend": self.tts_backend,
            "realtime_base_url": self.realtime_base_url or None,
            "realtime_api_key_env": self.realtime_api_key_env,
            # Presence only; the value never leaves the env.
            "realtime_api_key_present": bool(
                env.get(self.realtime_api_key_env)),
            "realtime_stt_model": self.realtime_stt_model,
            "realtime_tts_model": self.realtime_tts_model,
            "realtime_tts_voice": self.realtime_tts_voice,
            "record_seconds": self.record_seconds,
            "push_to_talk": self.push_to_talk,
            "approval_voice_confirm": self.approval_voice_confirm,
            "text_fallback": self.text_fallback,
        }


def _binary_state(command: str) -> str:
    """ok | missing | unparseable for a command template."""
    try:
        argv = _argv_template(command)
    except VoiceError:
        return "unparseable"
    program = argv[0]
    if os.sep in program:
        return "ok" if os.access(program, os.X_OK) else "missing"
    return "ok" if shutil.which(program) else "missing"


def _check(name, status, detail, fix=""):
    return {"name": name, "status": status,
            "detail": detail, "fix": fix}


def live_doctor(options: LiveVoiceOptions, environ=None,
                probe: bool = False, realtime=None) -> list:
    """Read-only live-voice checks, doctor.py entry shape.

    No mic is opened and nothing is spoken. ``probe`` is the one
    exception to no-network: it GETs the realtime /models route.
    Command strings and key values are never echoed.
    """
    env = os.environ if environ is None else environ
    checks = []
    for name, command, env_name, example in (
            ("voice_mic", options.mic_command,
             "STYX_VOICE_MIC_COMMAND",
             "arecord -d {seconds} -f cd {out}"),
            ("voice_speaker", options.speaker_command,
             "STYX_VOICE_SPEAKER_COMMAND", "aplay {file}")):
        if not command.strip():
            needed = name == "voice_mic" or (
                options.tts_backend == "realtime_http"
                or options.tts_writes_file)
            checks.append(_check(
                name, "warn" if needed else "ok",
                "%s not configured%s" % (
                    env_name,
                    "" if needed else
                    " (not needed: TTS speaks directly)"),
                fix="set %s='%s'" % (env_name, example)
                if needed else ""))
            continue
        state = _binary_state(command)
        if state == "ok":
            checks.append(_check(name, "ok",
                                 "%s configured, binary found"
                                 % env_name))
        elif state == "missing":
            checks.append(_check(
                name, "fail",
                "%s configured but its binary is not on PATH"
                % env_name,
                fix="install it or fix %s" % env_name))
        else:
            checks.append(_check(
                name, "fail",
                "%s cannot be parsed as an argv template"
                % env_name,
                fix="quote it like '%s'" % example))
    for name, backend in (("voice_stt", options.stt_backend),
                          ("voice_tts", options.tts_backend)):
        if backend == "none":
            checks.append(_check(
                name, "warn",
                "no %s backend configured"
                % ("speech-to-text" if name == "voice_stt"
                   else "text-to-speech"),
                fix="set the command or "
                    "STYX_VOICE_REALTIME_BASE_URL"))
        else:
            checks.append(_check(name, "ok",
                                 "%s backend: %s"
                                 % (name, backend)))
    if options.realtime_configured:
        parsed = urllib.parse.urlparse(options.realtime_base_url)
        host = (parsed.hostname or "").lower()
        loopback = host in ("localhost", "127.0.0.1", "::1")
        key_present = bool(env.get(options.realtime_api_key_env))
        if parsed.scheme not in ("http", "https") or not host:
            checks.append(_check(
                "voice_realtime", "fail",
                "realtime base URL is not an http(s) URL",
                fix="set STYX_VOICE_REALTIME_BASE_URL to an "
                    "OpenAI-compatible base, e.g. "
                    "https://api.openai.com/v1"))
        elif parsed.scheme == "http" and not loopback:
            checks.append(_check(
                "voice_realtime", "warn",
                "realtime endpoint is plain http off-loopback; "
                "the API key would travel unencrypted",
                fix="use https or a loopback server"))
        elif not key_present and not loopback:
            checks.append(_check(
                "voice_realtime", "warn",
                "realtime endpoint set but %s is not in the "
                "environment" % options.realtime_api_key_env,
                fix="export %s, or point "
                    "STYX_VOICE_REALTIME_API_KEY_ENV at the "
                    "variable holding the key"
                    % options.realtime_api_key_env))
        else:
            checks.append(_check(
                "voice_realtime", "ok",
                "realtime endpoint configured, key %s"
                % ("present" if key_present
                   else "not needed (loopback)")))
        if probe and parsed.scheme in ("http", "https") and host:
            client = realtime or RealtimeHttpClient(
                options, environ=env)
            try:
                models = client.probe()
                checks.append(_check(
                    "voice_realtime_probe", "ok",
                    "realtime /models answered (%d models)"
                    % len(models)))
            except VoiceError as exc:
                checks.append(_check(
                    "voice_realtime_probe", "fail", exc.message,
                    fix="check the endpoint, key, and network"))
    checks.append(_check(
        "voice_live", "ok" if options.live_ready else "warn",
        "live voice loop ready (push-to-talk %s, voice approval "
        "%s)" % ("on" if options.push_to_talk else "off",
                 "on" if options.approval_voice_confirm else "off")
        if options.live_ready else
        "live voice loop not ready; missing: %s"
        % "; ".join(options.missing()),
        fix="" if options.live_ready else
        "configure the missing stage, then run "
        "`styx voice doctor` again"))
    return checks


# -- command mic / speaker backends ----------------------------

def _run_binary(argv, stdin_bytes, timeout, cwd, what):
    try:
        result = subprocess.run(
            argv, input=stdin_bytes, capture_output=True,
            timeout=max(1.0, float(timeout)), cwd=cwd)
    except FileNotFoundError:
        raise VoiceError(
            "voice_command_not_found",
            "%s command not found: %s. Install it or fix the "
            "configured command." % (what, argv[0]))
    except subprocess.TimeoutExpired:
        raise VoiceError(
            "voice_timeout",
            "%s command timed out after %.0fs: %s"
            % (what, timeout, argv[0]))
    except OSError as exc:
        raise VoiceError("voice_failed",
                         "%s command failed to start: %s"
                         % (what, exc))
    if result.returncode != 0:
        detail = (result.stderr or b"").decode(
            "utf-8", "replace").strip()
        raise VoiceError(
            "voice_failed",
            "%s command exited %d: %s"
            % (what, result.returncode, detail[:500]))
    return result.stdout or b""


class CommandMicBackend:
    """Record one utterance with the operator's mic command."""

    def __init__(self, options: LiveVoiceOptions, runner=None):
        self.options = options
        self._runner = runner  # tests: fn(argv, stdin, timeout)

    def record(self, out_path: str, seconds: float = None) -> dict:
        if not self.options.mic_command.strip():
            raise VoiceError(
                "voice_not_configured",
                "microphone is not configured. Set "
                "STYX_VOICE_MIC_COMMAND to a command like "
                "'arecord -d {seconds} -f cd {out}'.")
        seconds = self.options.record_seconds \
            if seconds is None else float(seconds)
        argv = _argv_template(self.options.mic_command)
        uses_out = any("{out}" in part for part in argv)
        argv = [part.replace("{out}", out_path)
                    .replace("{seconds}", "%g" % seconds)
                for part in argv]
        # Recording itself takes `seconds`; the timeout is the
        # slack on top, not a cap inside the utterance.
        timeout = seconds + self.options.timeout_seconds
        cwd = os.path.abspath(self.options.workspace) \
            if os.path.isdir(self.options.workspace) else None
        if self._runner is not None:
            stdout = self._runner(argv, None, timeout)
        else:
            stdout = _run_binary(argv, None, timeout, cwd, "mic")
        if not uses_out:
            if not stdout:
                raise VoiceError(
                    "voice_failed",
                    "mic command has no {out} placeholder and "
                    "wrote no audio to stdout")
            with open(out_path, "wb") as handle:
                handle.write(stdout)
        if not os.path.isfile(out_path) \
                or os.path.getsize(out_path) == 0:
            raise VoiceError(
                "voice_failed",
                "mic command produced no audio at %s" % out_path)
        size = os.path.getsize(out_path)
        if size > MAX_AUDIO_BYTES:
            raise VoiceError(
                "invalid_args",
                "recorded audio is %d bytes; the cap is %d"
                % (size, MAX_AUDIO_BYTES))
        return {"audio_path": out_path, "audio_bytes": size,
                "seconds": seconds}


class CommandSpeakerBackend:
    """Play one audio file with the operator's speaker command."""

    def __init__(self, options: LiveVoiceOptions, runner=None):
        self.options = options
        self._runner = runner

    def play(self, file_path: str) -> dict:
        if not self.options.speaker_command.strip():
            raise VoiceError(
                "voice_not_configured",
                "speaker is not configured. Set "
                "STYX_VOICE_SPEAKER_COMMAND to a command like "
                "'aplay {file}'.")
        if not os.path.isfile(file_path):
            raise VoiceError("invalid_args",
                             "audio file not found: %s" % file_path)
        argv = _argv_template(self.options.speaker_command)
        uses_file = any("{file}" in part for part in argv)
        argv = [part.replace("{file}", file_path) for part in argv]
        stdin_bytes = None
        if not uses_file:
            with open(file_path, "rb") as handle:
                stdin_bytes = handle.read()
        cwd = os.path.abspath(self.options.workspace) \
            if os.path.isdir(self.options.workspace) else None
        if self._runner is not None:
            self._runner(argv, stdin_bytes,
                         self.options.timeout_seconds)
        else:
            _run_binary(argv, stdin_bytes,
                        self.options.timeout_seconds, cwd, "speaker")
        return {"played": file_path,
                "audio_bytes": os.path.getsize(file_path)}


# -- OpenAI-compatible realtime HTTP ---------------------------

class RealtimeHttpClient:
    """STT/TTS over an OpenAI-compatible HTTP base URL.

    /audio/transcriptions (multipart) and /audio/speech (JSON),
    the routes OpenAI and compatible local servers expose. The
    opener is injectable so tests never touch the network.
    """

    def __init__(self, options: LiveVoiceOptions, opener=None,
                 environ=None):
        self.options = options
        self._opener = opener or urllib.request.urlopen
        self._environ = os.environ if environ is None else environ

    @property
    def base_url(self) -> str:
        base = self.options.realtime_base_url.strip().rstrip("/")
        if not base:
            raise VoiceError(
                "voice_not_configured",
                "realtime HTTP is not configured. Set "
                "STYX_VOICE_REALTIME_BASE_URL to an "
                "OpenAI-compatible base like "
                "https://api.openai.com/v1.")
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme not in ("http", "https") \
                or not parsed.hostname:
            raise VoiceError(
                "voice_misconfigured",
                "realtime base URL is not an http(s) URL: %s"
                % base)
        if not parsed.path:
            base += "/v1"
        return base

    def _request(self, path, data=None, content_type=None):
        headers = {"Accept": "application/json"}
        key = self._environ.get(
            self.options.realtime_api_key_env, "")
        if key:
            headers["Authorization"] = "Bearer " + key
        if content_type:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers,
            method="POST" if data is not None else "GET")
        try:
            with self._opener(
                    request,
                    timeout=self.options.timeout_seconds) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode(
                    "utf-8", "replace").strip()[:300]
            except Exception:
                pass
            raise VoiceError(
                "voice_http_failed",
                "realtime %s answered HTTP %d%s"
                % (path, exc.code,
                   ": " + detail if detail else ""))
        except (urllib.error.URLError, OSError) as exc:
            raise VoiceError(
                "voice_http_failed",
                "realtime %s unreachable: %s" % (path, exc))

    def probe(self) -> list:
        raw = self._request("/models")
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise VoiceError(
                "voice_http_failed",
                "realtime /models did not return JSON")
        data = payload.get("data") if isinstance(payload, dict) \
            else None
        return data if isinstance(data, list) else []

    def transcribe(self, file_path: str) -> dict:
        if not os.path.isfile(file_path):
            raise VoiceError("invalid_args",
                             "audio file not found: %s" % file_path)
        size = os.path.getsize(file_path)
        if size > MAX_AUDIO_BYTES:
            raise VoiceError(
                "invalid_args",
                "audio file is %d bytes; the cap is %d"
                % (size, MAX_AUDIO_BYTES))
        with open(file_path, "rb") as handle:
            audio = handle.read()
        boundary = "styx-" + uuid.uuid4().hex
        filename = os.path.basename(file_path) or "audio.wav"
        mime = mimetypes.guess_type(filename)[0] \
            or "application/octet-stream"
        parts = []
        for name, value in (
                ("model", self.options.realtime_stt_model),
                ("response_format", "json")):
            parts.append(
                ("--%s\r\nContent-Disposition: form-data; "
                 "name=\"%s\"\r\n\r\n%s\r\n"
                 % (boundary, name, value)).encode())
        parts.append(
            ("--%s\r\nContent-Disposition: form-data; "
             "name=\"file\"; filename=\"%s\"\r\n"
             "Content-Type: %s\r\n\r\n"
             % (boundary, filename, mime)).encode())
        body = b"".join(parts) + audio \
            + ("\r\n--%s--\r\n" % boundary).encode()
        raw = self._request(
            "/audio/transcriptions", data=body,
            content_type="multipart/form-data; boundary=%s"
            % boundary)
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise VoiceError(
                "voice_http_failed",
                "realtime transcription did not return JSON")
        transcript = str(payload.get("text", "")).strip() \
            if isinstance(payload, dict) else ""
        return {"transcript": transcript, "audio_bytes": size}

    def synthesize(self, text: str) -> bytes:
        text = str(text or "").strip()
        if not text:
            raise VoiceError("invalid_args",
                             "synthesize needs text")
        body = json.dumps({
            "model": self.options.realtime_tts_model,
            "input": text[:MAX_SPEAK_CHARS],
            "voice": self.options.realtime_tts_voice,
            "response_format": "wav",
        }).encode()
        audio = self._request("/audio/speech", data=body,
                              content_type="application/json")
        if not audio:
            raise VoiceError(
                "voice_http_failed",
                "realtime speech returned no audio")
        if len(audio) > MAX_AUDIO_BYTES:
            raise VoiceError(
                "voice_http_failed",
                "realtime speech returned %d bytes; the cap "
                "is %d" % (len(audio), MAX_AUDIO_BYTES))
        return audio


# -- speech text helpers ---------------------------------------

def chunk_for_speech(text: str,
                     limit: int = SPEAK_CHUNK_CHARS) -> list:
    """Sentence-ish chunks under the TTS input cap."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text:
        return []
    chunks, current = [], ""
    for piece in re.split(r"(?<=[.!?])\s+", text):
        while len(piece) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(piece[:limit])
            piece = piece[limit:]
        if current and len(current) + 1 + len(piece) > limit:
            chunks.append(current)
            current = piece
        else:
            current = (current + " " + piece).strip()
    if current:
        chunks.append(current)
    return chunks


def speech_text(reply: str) -> str:
    """Make an agent reply speakable: drop code fences/markup."""
    text = re.sub(r"```.*?```", " Code block omitted. ",
                  str(reply or ""), flags=re.S)
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.M)
    text = text.replace("**", "").replace("`", "")
    return re.sub(r"\s+", " ", text).strip()


_YES = {"yes", "yeah", "yep", "approve", "approved", "confirm",
        "confirmed", "ok", "okay", "sure", "1"}
_NO = {"no", "nope", "deny", "denied", "reject", "rejected",
       "never", "2"}
_CANCEL = {"cancel", "abort", "3"}


def parse_voice_confirmation(text: str):
    """True / False / "cancel" / None (unrecognized).

    Safety rule: anything ambiguous, including a sentence with
    both yes and no in it, is None and never an approval.
    """
    words = re.findall(r"[a-z0-9']+", str(text or "").lower())
    if not words:
        return None
    joined = " ".join(words)
    if joined in ("go ahead", "do it", "yes please"):
        return True
    if joined in ("do not", "don't", "dont", "stop it"):
        return False
    hits = set()
    for word in words:
        if word in _YES:
            hits.add(True)
        elif word in _NO:
            hits.add(False)
        elif word in _CANCEL:
            hits.add("cancel")
    if len(hits) == 1:
        return hits.pop()
    return None


# -- the live loop ---------------------------------------------

@dataclass
class LiveVoiceSession:
    """One push-to-talk conversation.

    ``agent_fn(text, approval_callback)`` returns a reply string
    or a result dict with summary/status. Every stage is
    injectable (mic, speaker, stt_fn, tts_fn, realtime, provider)
    so tests run the whole loop on mocks.
    """

    options: LiveVoiceOptions
    agent_fn: object
    mic: object = None
    speaker: object = None
    provider: object = None      # CommandVoiceProvider
    realtime: object = None      # RealtimeHttpClient
    stt_fn: object = None        # fn(path) -> transcript str
    tts_fn: object = None        # fn(text) -> None, speaks it
    # None resolves to the builtins at construction time, so
    # embedders/tests patching builtins.input are honored.
    input_fn: object = None
    output_fn: object = None
    environ: object = None

    def __post_init__(self):
        if self.input_fn is None:
            self.input_fn = input
        if self.output_fn is None:
            self.output_fn = print
        if self.mic is None:
            self.mic = CommandMicBackend(self.options)
        if self.speaker is None:
            self.speaker = CommandSpeakerBackend(self.options)
        if self.provider is None:
            self.provider = CommandVoiceProvider(VoiceOptions(
                tts_command=self.options.tts_command,
                stt_command=self.options.stt_command,
                timeout_seconds=self.options.timeout_seconds,
                workspace=self.options.workspace))
        if self.realtime is None \
                and self.options.realtime_configured:
            self.realtime = RealtimeHttpClient(
                self.options, environ=self.environ)

    # stages ---------------------------------------------------
    def _temp_audio(self) -> str:
        handle = tempfile.NamedTemporaryFile(
            prefix="styx-voice-", suffix=".wav", delete=False)
        handle.close()
        return handle.name

    def transcribe_file(self, path: str) -> str:
        if self.stt_fn is not None:
            return str(self.stt_fn(path) or "").strip()
        if self.options.stt_backend == "command":
            return self.provider.transcribe(path)["transcript"]
        if self.options.stt_backend == "realtime_http":
            return self.realtime.transcribe(path)["transcript"]
        raise VoiceError(
            "voice_not_configured",
            "no speech-to-text backend; set "
            "STYX_VOICE_STT_COMMAND or "
            "STYX_VOICE_REALTIME_BASE_URL")

    def listen(self) -> str:
        """Record one utterance and transcribe it."""
        path = self._temp_audio()
        try:
            self.mic.record(path)
            return self.transcribe_file(path)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    def speak(self, text: str) -> dict:
        """Speak text through the configured TTS + speaker."""
        chunks = chunk_for_speech(speech_text(text))
        if not chunks:
            return {"spoken_chars": 0, "chunks": 0}
        if self.tts_fn is not None:
            for chunk in chunks:
                self.tts_fn(chunk)
            return {"spoken_chars": sum(len(c) for c in chunks),
                    "chunks": len(chunks)}
        if self.options.tts_backend == "command" \
                and not self.options.tts_writes_file:
            for chunk in chunks:
                self.provider.speak(chunk)
        elif self.options.tts_backend in ("command",
                                          "realtime_http"):
            for chunk in chunks:
                path = self._temp_audio()
                try:
                    if self.options.tts_backend == "command":
                        self.provider.speak(chunk, path)
                    else:
                        with open(path, "wb") as handle:
                            handle.write(
                                self.realtime.synthesize(chunk))
                    self.speaker.play(path)
                finally:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
        else:
            raise VoiceError(
                "voice_not_configured",
                "no text-to-speech backend; set "
                "STYX_VOICE_TTS_COMMAND or "
                "STYX_VOICE_REALTIME_BASE_URL")
        return {"spoken_chars": sum(len(c) for c in chunks),
                "chunks": len(chunks)}

    # approval -------------------------------------------------
    def approval_callback(self, command_or_key, cwd, risk,
                          reasons, detail=None):
        """Exact-approval prompt answered by voice, then typed.

        Same contract as cli.cli_approval_callback: True, False,
        or "cancel". Unrecognized speech is re-asked once, then
        a typed prompt, then denial: silence never approves.
        """
        summary = "Approval needed. Risk %s. %s" % (
            risk, str(command_or_key)[:200])
        self.output_fn("\nStyx approval: %s (cwd %s)"
                       % (command_or_key, cwd))
        for reason in reasons or []:
            self.output_fn("  - %s" % reason)
        if isinstance(detail, dict) and detail.get("diff"):
            # Exact detail on screen before any yes: voice
            # approval of a cron card the user never saw would
            # be a rubber stamp.
            self.output_fn(str(detail["diff"]))
        if self.options.approval_voice_confirm \
                and self.options.mic_command.strip() \
                and self.options.stt_backend != "none":
            try:
                self.speak(summary + " Say yes, no, or cancel.")
            except VoiceError as exc:
                self.output_fn("Styx: could not speak approval "
                               "prompt: %s" % exc.message)
            for _attempt in range(2):
                try:
                    if self.options.push_to_talk:
                        self.input_fn(
                            "Press Enter, then say yes/no/cancel: ")
                    heard = self.listen()
                except (EOFError, KeyboardInterrupt):
                    return False
                except VoiceError as exc:
                    self.output_fn("Styx: voice approval failed: "
                                   "%s" % exc.message)
                    break
                verdict = parse_voice_confirmation(heard)
                self.output_fn("Heard: %s" % (heard or "(nothing)"))
                if verdict is not None:
                    return verdict
                self.output_fn("Styx: not a clear yes/no/cancel.")
        try:
            answer = self.input_fn(
                "Approve? [yes / no / cancel]: ")
        except (EOFError, KeyboardInterrupt):
            return False
        verdict = parse_voice_confirmation(answer)
        return False if verdict is None else verdict

    # loop -----------------------------------------------------
    def _next_transcript(self):
        """One user turn's text, or None when the user quits."""
        if self.options.text_fallback \
                and not self.options.mic_command.strip():
            typed = self.input_fn("You (typed): ").strip()
            return typed or None
        if self.options.push_to_talk:
            pressed = self.input_fn(
                "Press Enter to talk (q to quit): ").strip()
            if pressed.lower() in ("q", "quit", "exit"):
                return None
            if pressed and self.options.text_fallback:
                return pressed
        self.output_fn("Listening for %.0fs..."
                        % self.options.record_seconds)
        return self.listen()

    def run_turn(self) -> dict:
        transcript = self._next_transcript()
        if transcript is None:
            return {"status": "quit", "transcript": "",
                    "reply": "", "spoken": False}
        normalized = re.sub(r"[^a-z ]", "",
                            transcript.lower()).strip()
        if normalized in QUIT_PHRASES:
            self._speak_quietly("Goodbye.")
            return {"status": "quit", "transcript": transcript,
                    "reply": "Goodbye.", "spoken": True}
        if not transcript.strip():
            reply = "I did not catch that. Please try again."
            self.output_fn("Styx: %s" % reply)
            spoken = self._speak_quietly(reply)
            return {"status": "empty", "transcript": "",
                    "reply": reply, "spoken": spoken}
        self.output_fn("You: %s" % transcript)
        result = self.agent_fn(transcript, self.approval_callback)
        if isinstance(result, dict):
            reply = str(result.get("summary")
                        or result.get("text")
                        or result.get("output") or "")
            status = str(result.get("status") or "finished")
            if not reply and result.get("error"):
                reply = "That failed: %s" % result["error"]
        else:
            reply, status = str(result or ""), "finished"
        if not reply.strip():
            reply = "Done."
        self.output_fn("Styx: %s" % reply)
        spoken, speak_error = True, ""
        try:
            self.speak(reply)
        except VoiceError as exc:
            spoken, speak_error = False, exc.message
            self.output_fn("Styx: could not speak reply: %s"
                           % exc.message)
        turn = {"status": status, "transcript": transcript,
                "reply": reply, "spoken": spoken}
        if speak_error:
            turn["speak_error"] = speak_error
        return turn

    def _speak_quietly(self, text) -> bool:
        try:
            self.speak(text)
            return True
        except VoiceError:
            return False

    def run(self, max_turns: int = 0) -> dict:
        """Loop until quit/EOF/Ctrl-C or max_turns (0 = no cap)."""
        if not self.options.live_ready and self.stt_fn is None \
                and self.tts_fn is None:
            raise VoiceError(
                "voice_not_configured",
                "live voice is not ready; missing: %s. Run "
                "`styx voice doctor` for setup."
                % "; ".join(self.options.missing()))
        turns = []
        try:
            while not max_turns or len(turns) < max_turns:
                try:
                    turn = self.run_turn()
                except VoiceError as exc:
                    self.output_fn("Styx: %s" % exc.message)
                    turn = {"status": "error", "transcript": "",
                            "reply": "", "spoken": False,
                            "error": exc.message}
                    turns.append(turn)
                    # A stage that cannot run will not heal by
                    # looping; stop instead of spinning.
                    break
                turns.append(turn)
                if turn["status"] == "quit":
                    break
        except (EOFError, KeyboardInterrupt):
            self.output_fn("Styx: voice session ended.")
        return {"status": "ended", "turns": turns,
                "turn_count": len(turns)}
