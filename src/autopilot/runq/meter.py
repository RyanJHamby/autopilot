"""Context meter: soft limit starts wind-down, hard limit ends the session and hands off."""
from __future__ import annotations

from dataclasses import dataclass

OK, WIND_DOWN, HANDOFF = "ok", "wind_down", "handoff"


@dataclass
class Limits:
    soft: int = 100_000
    hard: int = 250_000

    def __post_init__(self):
        if not 0 < self.soft < self.hard:
            raise ValueError("need 0 < soft < hard")


@dataclass
class Usage:
    context_tokens: int = 0        # size of the prompt the model last saw (the live context)
    input_tokens: int = 0          # uncached input billed this step
    cached_tokens: int = 0
    output_tokens: int = 0


def state(context_tokens: int, lim: Limits, headroom: int = 0) -> str:
    """headroom: tokens one more step is expected to add; we hand off early rather than overshoot the hard limit."""
    if context_tokens + headroom >= lim.hard:
        return HANDOFF
    if context_tokens >= lim.soft:
        return WIND_DOWN
    return OK


def billable(u: Usage, cache_weight: float = 0.1) -> int:
    """Budget units: uncached input + output + a fraction of cached reads."""
    return int(u.input_tokens + u.output_tokens + cache_weight * u.cached_tokens)
