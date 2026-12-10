"""Handbacks: the only thing that crosses from one session to the next. Small on purpose (target under ~1,500 tokens),
so a fresh session starts with the goal, what is known and what was already tried, not a transcript."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field

MAX_CHARS = 6000   # ~1,500 tokens
KEYS = ("status", "done", "findings", "files", "tried", "next", "needs_human")


@dataclass
class Handback:
    status: str = "partial"                      # done | partial | blocked
    done: list[str] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    tried: list[str] = field(default_factory=list)    # approaches that failed; the next session must not repeat them
    next: str = ""
    needs_human: list[str] = field(default_factory=list)

    def render(self) -> str:
        d = {k: v for k, v in asdict(self).items() if v}
        s = json.dumps(d, separators=(",", ":"))
        while len(s) > MAX_CHARS:             # trim the longest list from its oldest end, never 'tried' first
            lists = [(len(json.dumps(v)), k) for k, v in d.items() if isinstance(v, list) and len(v) > 1 and k != "tried"]
            if not lists:
                s = s[:MAX_CHARS]
                break
            _, k = max(lists)
            d[k] = d[k][1:]
            s = json.dumps(d, separators=(",", ":"))
        return s


def parse(text: str) -> Handback | None:
    """Find the last JSON object in an agent reply that looks like a handback."""
    for m in reversed(list(re.finditer(r"\{.*\}", text or "", re.S))):
        try:
            d = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(d, dict) and ("status" in d or "next" in d):
            hb = Handback()
            for k in KEYS:
                v = d.get(k)
                if v is None:
                    continue
                if k in ("status", "next"):
                    setattr(hb, k, str(v)[:500])
                elif isinstance(v, list):
                    setattr(hb, k, [str(x)[:400] for x in v][:30])
            if hb.status not in ("done", "partial", "blocked"):
                hb.status = "partial"
            return hb
    return None


def merge(old: Handback | None, new: Handback | None) -> Handback:
    """Carry 'tried' and 'needs_human' forward across a chain so later sessions keep the whole failure memory."""
    new = new or Handback(status="partial", next="continue toward the goal")
    if old:
        new.tried = list(dict.fromkeys(old.tried + new.tried))
        new.needs_human = list(dict.fromkeys(old.needs_human + new.needs_human))
    return new


WIND_DOWN = ("Wind down now. Finish only the current small step, then reply with ONLY a JSON object with keys "
             '"status" (done|partial|blocked), "done", "findings", "files", "tried", "next", "needs_human". '
             "Keep it under 1,500 tokens. Put failed approaches in tried.")
