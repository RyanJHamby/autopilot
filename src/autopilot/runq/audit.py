"""Append-only audit trail for runq on the host: one JSON line per event, each carrying the sha256 of the line before it, so an
edit or a deleted line breaks the chain (`verify`). The file belongs to apx (0600, in a 0700 directory); the agent account that
runs the model cannot read or write it. Token spend per step is in the queue database's `spend` table; this file is the
who/what/when: intake, start, halt, finish, PR, recovery.

    python -m autopilot.runq.audit verify [PATH]"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

from .store import iso, now

GENESIS = "0" * 64


def path() -> Path:
    return Path(os.path.expanduser(os.environ.get("RUNQ_AUDIT", "~/.apx/runq/audit.jsonl")))


def _last_hash(p: Path) -> str:
    if not p.exists() or p.stat().st_size == 0:
        return GENESIS
    with open(p, "rb") as f:
        f.seek(max(0, p.stat().st_size - 4096))
        last = f.read().splitlines()[-1]
    return hashlib.sha256(last).hexdigest()


def log(event: str, p: Path | None = None, **fields) -> None:
    p = p or path()
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {"at": iso(now()), "event": event, **fields, "prev": _last_hash(p)}
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps(rec, sort_keys=True, default=str) + "\n")


def verify(p: Path | None = None) -> tuple[bool, str]:
    p = p or path()
    prev = GENESIS
    for n, line in enumerate(p.read_bytes().splitlines(), 1) if p.exists() else []:
        if json.loads(line).get("prev") != prev:
            return False, f"chain broken at line {n}"
        prev = hashlib.sha256(line).hexdigest()
    return True, "ok"


if __name__ == "__main__":
    if sys.argv[1:2] == ["verify"]:
        ok, msg = verify(Path(sys.argv[2]) if len(sys.argv) > 2 else None)
        print(msg)
        sys.exit(0 if ok else 1)
    print(__doc__)
