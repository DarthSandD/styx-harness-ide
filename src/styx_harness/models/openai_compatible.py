"""OpenAI-compatible provider adapter, including 9Router-style routers.

This adapter calls an HTTP chat completions endpoint directly. It
does not invoke any Hermes or Claude binary, shell wrapper, or other
agent CLI. That is the point of the own-agent-loop direction: Styx
owns the loop, the router only supplies model text.

Configuration, all from the environment or CLI flags, never hard-coded:
  STYX_BASE_URL  e.g. http://127.0.0.1:20128/v1 for a local 9Router
  STYX_MODEL     e.g. darren1 or Claude111 on that router
  STYX_API_KEY   the key for that router; empty means the request will
                  fail at the server, and the error is reported, not hidden.

The model is asked to return one JSON action only, matching the
schema in models/base.py. Invalid JSON is a provider failure, counted
by the runtime, never silently treated as a command.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from styx_harness.models.base import ModelProvider

SYSTEM_PROMPT = (
    "You are Styx, a careful coding agent. "
    "Work like this, in order: list_files to see the workspace, "
    "read_file to read anything before you change it, make the smallest "
    "safe change with write_file or terminal, then verify with a read, "
    "a list, or a test command, then finish with a plain summary. "
    "Return exactly one JSON object, no other text. "
    "Tools: list_files {subdir}, read_file {path}, write_file {path, content}, "
    "search_files {query}, terminal {command}, finish {summary}, "
    "ask_user {question}, remember {kind, text}. "
    "Prefer file tools over shell redirection for reading and writing. "
    "Never claim success without a tool result that shows it. "
    "Example list action: {\"type\": \"list_files\"}. "
    "Example read action: {\"type\": \"read_file\", \"path\": \"hello.txt\"}. "
    "Example write action: {\"type\": \"write_file\", \"path\": \"hello.txt\", \"content\": \"Hello from Styx\\n\"}. "
    "Example finish action: {\"type\": \"finish\", \"summary\": \"Done.\"}."
)


class OpenAICompatibleProvider(ModelProvider):
    name = "openai_compatible"

    def __init__(self, base_url: str, model: str, api_key: str = "", timeout_seconds: float = 60.0):
        if not base_url:
            raise ValueError("base_url is required for the OpenAI-compatible provider")
        if not model:
            raise ValueError("model is required for the OpenAI-compatible provider")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds

    def next_action(self, context: dict) -> dict:
        task = context.get("task", "")
        history = context.get("history", [])[-10:]
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.append({"role": "user", "content": "Task: %s\nHistory (most recent first is last): %s" % (task, json.dumps(history))})
        payload = json.dumps({
            "model": self.model,
            "messages": messages,
            "temperature": 0.2,
        }).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json", "Authorization": "Bearer %s" % self.api_key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError("model request failed with HTTP %s" % exc.code) from exc
        except Exception as exc:
            raise RuntimeError("model request failed: %s" % exc) from exc
        try:
            content = body["choices"][0]["message"]["content"]
            action = json.loads(content)
        except (KeyError, IndexError, ValueError) as exc:
            raise RuntimeError("model did not return a valid JSON action") from exc
        if not isinstance(action, dict) or "type" not in action:
            raise RuntimeError("model action missing type")
        return action
