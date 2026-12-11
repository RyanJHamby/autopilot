"""`python -m autopilot.runq.cli` — queue, stop and run bounded agent jobs.
  add BRIEF.(yaml|json)     validate and queue a brief
  ls [--all]                queued/running/paused jobs (or every job)
  show ID                   brief, state, attempts, sessions, last handback
  pause ID | resume ID      hold a job or put it back in the queue
  stop ID                   stop a job for good
  stop-all | start-all      create or remove the STOP file (nothing starts while it exists; running jobs halt at the next step)
  run [--once]              start the next runnable job (one at a time); without --once, keep going until nothing is runnable
  budget                    tokens used and left per provider (day and week)
  host-run                  on the apx host only: import `runq` issue briefs, then run at most one job as the agent account
                            and open its PR (runq.host; the systemd timer calls this)
Config: RUNQ_CONFIG, else policy/runq.yaml if the owner made one (agents may not edit policy/), else the shipped
defaults.yaml. Queue: ~/.local/state/runq/runq.sqlite (RUNQ_DB to override)."""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

import yaml

from . import adapters as admod
from .brief import Brief, BriefError
from .budget import Budget, remaining
from .meter import Limits
from .runner import Config, run_next
from .store import Store, now

ROOT = Path(__file__).resolve().parents[3]


def load_config(path: str | None = None) -> tuple[Config, dict]:
    owner = ROOT / "policy/runq.yaml"
    p = Path(path or os.environ.get("RUNQ_CONFIG") or (owner if owner.exists() else Path(__file__).with_name("defaults.yaml")))
    raw = yaml.safe_load(p.read_text())
    lim = raw.get("limits", {})
    cfg = Config(
        limits=Limits(int(lim.get("soft_tokens", 100_000)), int(lim.get("hard_tokens", 250_000))),
        headroom=int(lim.get("headroom_tokens", 30_000)),
        step_turns=int(raw.get("step_turns", 8)),
        max_steps=int(raw.get("max_steps_per_session", 25)),
        job_cap_tokens=int(raw.get("job_cap_tokens", 1_500_000)),
        cache_weight=float(raw.get("cache_weight", 0.1)),
        budgets={k: Budget(int(v["day"]), int(v["week"])) for k, v in (raw.get("budgets") or {}).items()},
        routes=raw.get("routes") or {},
        stop_file=os.path.expanduser(raw.get("stop_file", "~/.local/state/runq/STOP")),
        outbox=os.path.expanduser(raw.get("outbox", "~/.local/state/runq/outbox.jsonl")),
    )
    if raw.get("respect_work_hours_freeze", True):
        from autopilot.apx import freeze_gate
        cfg.gate = freeze_gate.frozen_reason
    return cfg, raw


def store() -> Store:
    p = Path(os.path.expanduser(os.environ.get("RUNQ_DB", "~/.local/state/runq/runq.sqlite")))
    p.parent.mkdir(parents=True, exist_ok=True)
    return Store(p)


def main(argv: list[str] | None = None) -> int:
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = a[0], a[1:]
    s = store()
    if cmd == "add":
        text = Path(rest[0]).read_text()
        d = yaml.safe_load(text)
        try:
            b = Brief.from_dict(d)
        except BriefError as e:
            print(f"brief rejected: {e}", file=sys.stderr)
            return 2
        print(s.add(b.to_dict()))
    elif cmd == "ls":
        states = None if "--all" in rest else ("queued", "running", "paused")
        rows = s.list(states) if states else s.list()
        for r in rows:
            goal = json.loads(r["brief"])["goal"][:70]
            print(f"{r['id']:>4} p{r['priority']:<3} {r['state']:<8} s{r['sessions']} a{r['attempts']} {r['provider'] or '-':<7} {goal}  {r['reason'][:60]}")
    elif cmd == "show":
        r = s.get(int(rest[0]))
        print(json.dumps({k: r[k] for k in r.keys()}, indent=1))
    elif cmd in ("pause", "resume", "stop"):
        s.set(int(rest[0]), state={"pause": "paused", "resume": "queued", "stop": "stopped"}[cmd], reason=f"owner {cmd}")
        print(f"{rest[0]} -> {cmd}")
    elif cmd in ("stop-all", "start-all"):
        cfg, _ = load_config()
        f = Path(cfg.stop_file)
        if cmd == "stop-all":
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(dt.datetime.now().isoformat())
        elif f.exists():
            f.unlink()
        print(f"STOP file {'created' if cmd == 'stop-all' else 'removed'}: {f}")
    elif cmd == "run":
        cfg, raw = load_config()
        ads = admod.build(raw)
        while True:
            job, res = run_next(s, cfg, ads)
            print(f"job {job}: {res}")
            if job is None or "--once" in rest:
                break
    elif cmd == "host-run":
        from . import host
        cfg, _ = load_config()
        job, res = host.run_once(host.from_apx_env(), s, cfg)
        print(f"job {job}: {res}")
    elif cmd == "budget":
        cfg, _ = load_config()
        t = now()
        for p, b in cfg.budgets.items():
            day = s.used(t - dt.timedelta(days=1), p)
            week = s.used(t - dt.timedelta(days=7), p)
            print(f"{p}: day {day}/{b.day}, week {week}/{b.week}, left {remaining(s, p, b, t)}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
