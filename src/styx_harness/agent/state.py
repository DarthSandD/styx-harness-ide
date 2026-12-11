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
