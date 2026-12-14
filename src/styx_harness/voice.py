"""Voice seam: pluggable TTS/STT through operator commands.

Styx bundles no voice provider and no API keys. The operator
configures a command for each direction; the harness runs it as
an argv list (never a shell) and reports honestly when nothing
is configured. Examples:

  STYX_VOICE_TTS_COMMAND="espeak-ng {text}"
  STYX_VOICE_TTS_COMMAND="piper --model voice.onnx --output_file {out}"
      (text arrives on stdin when {text} is absent)
  STYX_VOICE_STT_COMMAND="whisper-cli -f {file} -nt"
      (transcript is read from stdout)

Placeholders: {text} and {out} for speak, {file} for transcribe.
A command with no placeholder receives its input on stdin (speak)
or is an error (transcribe needs {file} to know what to read).
Untrusted workspace settings cannot configure these commands
(settings.UNTRUSTED_BLOCKED_KEYS): a voice command is operator
command execution by design.

The provider interface is the seam: CommandVoiceProvider is the
shipped implementation, and tests or embedders can substitute
any object with speak()/transcribe()/status().
"""
from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass

MAX_SPEAK_CHARS = 10000
MAX_AUDIO_BYTES = 100 * 1024 * 1024


class VoiceError(Exception):
    """Structured voice failure. kind is machine-readable."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass
class VoiceOptions:
    tts_command: str = ""
    stt_command: str = ""
    timeout_seconds: float = 120.0
    workspace: str = "."

    @classmethod
    def from_config(cls, config, workspace: str = "") -> "VoiceOptions":
        return cls(
            tts_command=str(getattr(config, "voice_tts_command", "")
                            or ""),
            stt_command=str(getattr(config, "voice_stt_command", "")
                            or ""),
            timeout_seconds=float(getattr(
                config, "voice_timeout_seconds", 120.0) or 120.0),
            workspace=workspace
            or str(getattr(config, "workspace", ".") or "."))


def _argv_template(command: str) -> list:
    try:
        argv = shlex.split(command, posix=(os.name != "nt"))
        if os.name == "nt":
            # Non-POSIX shlex keeps the quotes; strip one pair so
            # quoted templates work the same on Windows.
            argv = [a[1:-1] if len(a) >= 2 and a[0] == a[-1]
                    and a[0] in ('"', "'") else a for a in argv]
    except ValueError as exc:
        raise VoiceError(
            "voice_misconfigured",
            "voice command cannot be parsed: %s" % exc)
    if not argv:
        raise VoiceError("voice_not_configured",
                         "voice command is empty")
    return argv


class CommandVoiceProvider:
    """TTS/STT by running the operator-configured argv template."""

    def __init__(self, options: VoiceOptions):
        self.options = options

    def status(self) -> dict:
        return {
            "tts_configured": bool(self.options.tts_command.strip()),
            "stt_configured": bool(self.options.stt_command.strip()),
            # The command itself is operator configuration, safe
            # to show; it must never contain a key (keys belong
            # in the command's own environment, not in argv).
            "tts_command": self.options.tts_command or None,
            "stt_command": self.options.stt_command or None,
        }

    def _run(self, argv: list, stdin_text: str | None) -> str:
        try:
            result = subprocess.run(
                argv, input=stdin_text, capture_output=True,
                text=True,
                timeout=max(1.0, float(self.options.timeout_seconds)),
                cwd=os.path.abspath(self.options.workspace)
                if os.path.isdir(self.options.workspace) else None)
        except FileNotFoundError:
            raise VoiceError(
                "voice_command_not_found",
                "voice command not found: %s. Install it or fix "
                "the configured command." % argv[0])
        except subprocess.TimeoutExpired:
            raise VoiceError(
                "voice_timeout",
                "voice command timed out after %.0fs: %s"
                % (self.options.timeout_seconds, argv[0]))
        except OSError as exc:
            raise VoiceError(
                "voice_failed",
                "voice command failed to start: %s" % exc)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise VoiceError(
                "voice_failed",
                "voice command exited %d: %s"
                % (result.returncode, detail[:500]))
        return result.stdout or ""

    def speak(self, text: str, out_path: str = "") -> dict:
        text = str(text or "")
        if not text.strip():
            raise VoiceError("invalid_args", "speak needs text")
        if len(text) > MAX_SPEAK_CHARS:
            raise VoiceError(
                "invalid_args",
                "speak text is %d chars; the cap is %d"
                % (len(text), MAX_SPEAK_CHARS))
        if not self.options.tts_command.strip():
            raise VoiceError(
                "voice_not_configured",
                "text-to-speech is not configured. Set "
                "STYX_VOICE_TTS_COMMAND (or voice_tts_command in "
                "user settings) to a command like "
                "'espeak-ng {text}' or 'piper --output_file "
                "{out}'. Styx bundles no voice provider or keys.")
        argv = _argv_template(self.options.tts_command)
        uses_text = any("{text}" in part for part in argv)
        uses_out = any("{out}" in part for part in argv)
        if uses_out and not out_path:
            raise VoiceError(
                "invalid_args",
                "the configured TTS command writes to {out}; "
                "give output_path")
        if out_path and not uses_out:
            raise VoiceError(
                "invalid_args",
                "output_path was given but the configured TTS "
                "command has no {out} placeholder; it speaks "
                "directly instead")
        argv = [part.replace("{text}", text).replace("{out}", out_path)
                for part in argv]
        self._run(argv, None if uses_text else text)
        result = {"spoken_chars": len(text)}
        if out_path:
            result["output_path"] = out_path
            try:
                result["output_bytes"] = os.path.getsize(out_path)
            except OSError:
                result["output_bytes"] = None
        return result

    def transcribe(self, file_path: str) -> dict:
        if not self.options.stt_command.strip():
            raise VoiceError(
                "voice_not_configured",
                "speech-to-text is not configured. Set "
                "STYX_VOICE_STT_COMMAND (or voice_stt_command in "
                "user settings) to a command like "
                "'whisper-cli -f {file} -nt' that prints the "
                "transcript to stdout. Styx bundles no voice "
                "provider or keys.")
        if not os.path.isfile(file_path):
            raise VoiceError("invalid_args",
                             "audio file not found: %s" % file_path)
        size = os.path.getsize(file_path)
        if size > MAX_AUDIO_BYTES:
            raise VoiceError(
                "invalid_args",
                "audio file is %d bytes; the cap is %d"
                % (size, MAX_AUDIO_BYTES))
        argv = _argv_template(self.options.stt_command)
        if not any("{file}" in part for part in argv):
            raise VoiceError(
                "voice_misconfigured",
                "the configured STT command has no {file} "
                "placeholder, so it cannot know what to "
                "transcribe")
        argv = [part.replace("{file}", file_path) for part in argv]
        transcript = self._run(argv, None).strip()
        return {"transcript": transcript, "audio_bytes": size}
