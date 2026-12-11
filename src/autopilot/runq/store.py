"""SQLite job queue and token ledger. Jobs: queued -> running -> done | blocked | failed | stopped; paused is a hold.
Ordering: priority (lower first), then age, with aging so a low-priority job is not starved forever."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

STATES = ("queued", "running", "paused", "done", "blocked", "failed", "stopped")
SCHEMA = """
create table if not exists jobs(
  id integer primary key, created text not null, brief text not null, priority integer not null,
  state text not null default 'queued', attempts integer not null default 0, sessions integer not null default 0,
  handback text not null default '', reason text not null default '', provider text not null default '',
  updated text not null);
create table if not exists spend(
  id integer primary key, at text not null, job integer not null, provider text not null, model text not null,
  units integer not null, context integer not null);
"""


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def add(self, brief: dict, t: dt.datetime | None = None) -> int:
        t = t or now()
        cur = self.db.execute("insert into jobs(created, brief, priority, updated) values (?,?,?,?)",
                              (iso(t), json.dumps(brief), int(brief.get("priority", 50)), iso(t)))
        self.db.commit()
        return cur.lastrowid

    def get(self, job: int):
        return self.db.execute("select * from jobs where id=?", (job,)).fetchone()

    def set(self, job: int, **kw):
        if "state" in kw and kw["state"] not in STATES:
            raise ValueError(kw["state"])
        kw["updated"] = iso(now())
        cols = ", ".join(f"{k}=?" for k in kw)
        self.db.execute(f"update jobs set {cols} where id=?", (*kw.values(), job))
        self.db.commit()

    def list(self, states=STATES):
        q = ",".join("?" * len(states))
        return self.db.execute(f"select * from jobs where state in ({q}) order by priority, created", tuple(states)).fetchall()

    def ordered(self, t: dt.datetime | None = None, aging_per_day: int = 5):
        """Queued jobs by effective priority: priority minus aging_per_day for each day waited."""
        t = t or now()
        rows = self.list(("queued",))

        def eff(r):
            waited = (t - dt.datetime.fromisoformat(r["created"])).total_seconds() / 86400
            return (r["priority"] - aging_per_day * waited, r["created"])
        return sorted(rows, key=eff)

    def record(self, job: int, provider: str, model: str, units: int, context: int, t: dt.datetime | None = None):
        self.db.execute("insert into spend(at, job, provider, model, units, context) values (?,?,?,?,?,?)",
                        (iso(t or now()), job, provider, model, units, context))
        self.db.commit()

    def job_used(self, job: int) -> int:
        return int(self.db.execute("select coalesce(sum(units),0) from spend where job = ?", (job,)).fetchone()[0])

    def used(self, since: dt.datetime, provider: str | None = None) -> int:
        q, a = "select coalesce(sum(units),0) from spend where at >= ?", [iso(since)]
        if provider:
            q, a = q + " and provider = ?", a + [provider]
        return int(self.db.execute(q, a).fetchone()[0])
