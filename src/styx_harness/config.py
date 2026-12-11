"""Configuration for Styx.

Sources, in increasing priority: defaults, config file, environment
variables, CLI arguments (applied by the CLI after loading).

No secret is ever given a default value. API keys come only from the
environment, never from a checked-in file. See .env.example.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class StyxConfig:
    workspace: str = "./workspace"
    provider: str = "mock"
    model: str = ""
    base_url: str = ""
    api_key_env: str = "STYX_API_KEY"
    max_iterations: int = 20
    max_consecutive_failures: int = 3
    max_approvals: int = 10
    max_session_seconds: float = 600.0
    command_timeout_seconds: float = 30.0
    max_output_chars: int = 20000
    auto_approve_low: bool = True
    auto_approve_medium: bool = False
    auto_approve_high: bool = False
    allow_network: bool = False
    data_dir: str = "./data"
    session_id: str = ""

    @classmethod
    def from_env(cls) -> "StyxConfig":
        return cls(
            provider=os.environ.get("STYX_PROVIDER", "mock"),
            model=os.environ.get("STYX_MODEL", ""),
            base_url=os.environ.get("STYX_BASE_URL", ""),
            max_iterations=_env_int("STYX_MAX_ITERATIONS", 20),
            max_consecutive_failures=_env_int("STYX_MAX_CONSECUTIVE_FAILURES", 3),
            max_approvals=_env_int("STYX_MAX_APPROVALS", 10),
            max_session_seconds=_env_float("STYX_MAX_SESSION_SECONDS", 600.0),
            command_timeout_seconds=_env_float("STYX_COMMAND_TIMEOUT", 30.0),
            max_output_chars=_env_int("STYX_MAX_OUTPUT_CHARS", 20000),
            auto_approve_low=_env_bool("STYX_AUTO_APPROVE_LOW", True),
            auto_approve_medium=_env_bool("STYX_AUTO_APPROVE_MEDIUM", False),
            auto_approve_high=_env_bool("STYX_AUTO_APPROVE_HIGH", False),
            allow_network=_env_bool("STYX_ALLOW_NETWORK", False),
        )

    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "")


def _minimal_yaml_load(text: str) -> dict:
    """Minimal YAML reader for flat and nested scalar maps and lists.

    Only for the documented example config. Full YAML needs PyYAML, which
    is optional and never required to run the harness. Keys are simple
    strings, values are strings, numbers, booleans, or null, plus nested
    maps by two-space indentation and dash lists.
    """
    root: dict = {}
    stack: list[tuple[int, object]] = [(-1, root)]
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.strip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if line.startswith("- "):
            value = _yaml_scalar(line[2:].strip())
            if isinstance(parent, list):
                parent.append(value)
            continue
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip().strip('"').strip("'")
        rest = rest.strip()
        if rest == "":
            # Look ahead is not needed: create a dict, replaced by a list
            # if the next non-empty line starts with a dash. We handle
            # that by keeping the dict and converting on first dash use
            # in the caller path below; simpler: use a list placeholder
            # object that the dash branch can fill.
            container: dict = {}
            if isinstance(parent, dict):
                parent[key] = container
            stack.append((indent, container))
        else:
            if isinstance(parent, dict):
                parent[key] = _yaml_scalar(rest)
    return root


def _yaml_scalar(text: str) -> object:
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


def load_config_file(path: str) -> dict:
    if not path or not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    if path.endswith(".json"):
        return json.loads(text)
    if path.endswith((".yaml", ".yml")):
        try:
            import yaml  # type: ignore

            data = yaml.safe_load(text)
            return data if isinstance(data, dict) else {}
        except ImportError:
            return _minimal_yaml_load(text)
    raise ValueError("config file must end in .json, .yaml, or .yml")


def apply_config_dict(config: StyxConfig, data: dict) -> StyxConfig:
    for key, value in data.items():
        if hasattr(config, key):
            setattr(config, key, value)
    # Nested sections in the example file, e.g. limits: {max_iterations: 10}
    limits = data.get("limits") if isinstance(data, dict) else None
    if isinstance(limits, dict):
        for key, value in limits.items():
            if hasattr(config, key):
                setattr(config, key, value)
    provider = data.get("provider") if isinstance(data, dict) else None
    if isinstance(provider, dict):
        if "name" in provider:
            config.provider = str(provider["name"])
        if "model" in provider:
            config.model = str(provider["model"])
        if "base_url" in provider:
            config.base_url = str(provider["base_url"])
    return config
