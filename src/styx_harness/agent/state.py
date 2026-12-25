"""Agent state for one bounded run."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AgentState:
    task: str
    iterations: int = 0
    consecutive_failures: int = 0
    approval_requests: int = 0
    commands_run: list[str] = field(default_factory=list)
    files_changed: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    status: str = "running"
    summary: str = ""
    tool_calls: int = 0
    usage: dict = field(default_factory=lambda: {
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    })
    # Most recent turn's normalised usage (Stage 62 prompt-cache
    # view); empty until a turn reports input tokens.
    last_usage: dict = field(default_factory=dict)
    cost_usd: float = 0.0
    cost_known: bool = False
    messages: list[dict] = field(default_factory=list)
