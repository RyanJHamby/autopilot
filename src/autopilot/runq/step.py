"""One agent step's result, shared by the runner and the adapters."""
from __future__ import annotations

from dataclasses import dataclass, field

from .meter import Usage


@dataclass
class Step:
    text: str = ""
    session_id: str | None = None
    usage: Usage = field(default_factory=Usage)
    error: str = ""
