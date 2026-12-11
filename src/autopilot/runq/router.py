"""Model routing: a brief names a model class (plan | code | chore); config maps each class to an ordered list of
provider/model choices. The first choice whose provider is enabled and has budget wins."""
from __future__ import annotations

from dataclasses import dataclass

from .budget import Budget, fits
from .store import Store


@dataclass
class Choice:
    provider: str
    model: str | None      # None = the provider's default


def choose(model_class: str, routes: dict[str, list[dict]], budgets: dict[str, Budget], store: Store,
           need: int, enabled: set[str], t=None, reserved: dict[str, int] | None = None) -> tuple[Choice | None, list[str]]:
    why = []
    for r in routes.get(model_class, []):
        p = r["provider"]
        if p not in enabled:
            why.append(f"{p}: adapter not enabled")
            continue
        ok, msg = fits(store, p, budgets, need, t, (reserved or {}).get(p, 0))
        why.append(msg)
        if ok:
            return Choice(p, r.get("model")), why
    return None, why
