"""Token budgets per provider, rolling day and week, plus a running job's reserve. Fail closed: no budget configured
for a provider means it is not usable."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .store import Store, now


@dataclass
class Budget:
    day: int
    week: int


def remaining(store: Store, provider: str, b: Budget, t: dt.datetime | None = None, reserved: int = 0) -> int:
    t = t or now()
    left_day = b.day - store.used(t - dt.timedelta(days=1), provider) - reserved
    left_week = b.week - store.used(t - dt.timedelta(days=7), provider) - reserved
    return min(left_day, left_week)


def fits(store: Store, provider: str, budgets: dict[str, Budget], need: int, t=None, reserved: int = 0) -> tuple[bool, str]:
    b = budgets.get(provider)
    if b is None:
        return False, f"no budget configured for {provider}"
    left = remaining(store, provider, b, t, reserved)
    if left < need:
        return False, f"{provider}: {left} tokens left in the window, job reserves {need}"
    return True, f"{provider}: {left} left"
