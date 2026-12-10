"""Run one job: a chain of bounded sessions with metering, wind-down, handoff, checks and loop guards.

Per session: steps of `step_turns` agent turns. After each step the meter reads the live context:
  under soft  -> "Continue."
  soft..hard  -> one wind-down prompt; the reply must be a handback; the session ends
  near hard   -> the session ends now; the next session starts from the last handback (or a minimal one)
A handback with status done triggers the definition-of-done checks. A failing check counts one attempt; the same failure
fingerprint twice, max_attempts, max_handoffs, max_steps or two adapter errors in a row stop the job as blocked/failed.
needs_human items go to the outbox (one JSON line each) and never block the run."""
from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import handback as hbmod
from .brief import Brief, render
from .budget import remaining
from .meter import HANDOFF, WIND_DOWN, Limits, billable, state
from .router import choose
from .store import Store, iso, now


@dataclass
class Config:
    limits: Limits = field(default_factory=Limits)
    headroom: int = 30_000                 # expected growth of one step; hand off before it would cross hard
    step_turns: int = 8
    max_steps: int = 25                    # per session
    cache_weight: float = 0.1
    budgets: dict = field(default_factory=dict)      # provider -> Budget
    routes: dict = field(default_factory=dict)       # model_class -> [{provider, model}]
    stop_file: str = ""
    outbox: str = ""
    check_timeout: int = 900
    job_cap_tokens: int = 1_500_000        # hard ceiling on one job's budget units, across all its sessions and attempts
    rules_in_prompt: bool = True           # False when the adapter carries brief.RULES in the system prompt (host mode)
    gate: object = None                    # callable() -> reason str | None (work-hours freeze); None = open


def run_checks(cmds: list[str], cwd: str, timeout: int) -> tuple[bool, str]:
    for c in cmds:
        try:
            p = subprocess.run(c, shell=True, cwd=cwd or None, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, f"$ {c}\ntimeout after {timeout}s"
        if p.returncode != 0:
            return False, f"$ {c}\nexit {p.returncode}\n{(p.stdout + p.stderr)[-1500:]}"
    return True, "all checks passed"


def fingerprint(text: str) -> str:
    import re
    norm = re.sub(r"\d+(\.\d+)?", "N", text)            # ignore timings, line numbers, counts
    return hashlib.sha256(norm.encode()).hexdigest()[:16]


def _outbox(cfg: Config, job: int, items: list[str]):
    if not items or not cfg.outbox:
        return
    Path(cfg.outbox).parent.mkdir(parents=True, exist_ok=True)
    with open(cfg.outbox, "a") as f:
        for it in items:
            f.write(json.dumps({"at": iso(now()), "job": job, "needs_human": it}) + "\n")


def halted(cfg: Config, store: Store, job: int) -> str | None:
    if cfg.stop_file and Path(cfg.stop_file).exists():
        return "STOP file present"
    st = store.get(job)["state"]
    if st in ("paused", "stopped"):
        return f"job {st} by owner"
    if cfg.gate:
        r = cfg.gate()
        if r:
            return f"gate: {r}"
    return None


def over_budget(cfg: Config, store: Store, job: int, provider: str) -> tuple[str, str] | None:
    """Checked after every step, so a job cannot run past a budget it fitted when it started. Returns (state, reason) or None."""
    if store.job_used(job) >= cfg.job_cap_tokens:
        return "blocked", f"job token cap reached ({cfg.job_cap_tokens})"
    b = cfg.budgets.get(provider)
    if b is None or remaining(store, provider, b) <= 0:
        return "queued", f"waiting: {provider} budget used up for this window"
    return None


def run_job(store: Store, job: int, cfg: Config, adapters: dict, cwd: str = "", checker=run_checks) -> str:
    row = store.get(job)
    brief = Brief.from_dict(json.loads(row["brief"]))
    if brief.deadline and brief.deadline < iso(now())[:10]:
        store.set(job, state="stopped", reason="deadline passed")
        return "stopped"
    choice, why = choose(brief.model_class, cfg.routes, cfg.budgets, store, brief.reserve_tokens, set(adapters))
    if choice is None:
        store.set(job, reason="waiting: " + "; ".join(why))
        return "waiting"
    ad = adapters[choice.provider]
    store.set(job, state="running", provider=choice.provider, reason="")
    hb = hbmod.parse(row["handback"]) if row["handback"] else None
    attempts, sessions, last_fp, errors = row["attempts"], row["sessions"], "", 0

    while True:
        if sessions > brief.max_handoffs:
            store.set(job, state="blocked", reason=f"hit max_handoffs={brief.max_handoffs}", handback=hbmod.merge(None, hb).render())
            return "blocked"
        sessions += 1
        store.set(job, sessions=sessions)
        prompt = render(brief, hb.render() if hb else "", attempts + 1, sessions, rules=cfg.rules_in_prompt)
        sid, winding, steps = None, False, 0
        session_done = False
        while not session_done:
            r = halted(cfg, store, job)
            if r:
                if store.get(job)["state"] == "running":
                    store.set(job, state="queued", reason=r)    # gate or STOP: resumes from the handback when it lifts
                store.set(job, handback=(hb or hbmod.Handback()).render())
                return "halted"
            steps += 1
            if steps > cfg.max_steps:
                hb = hbmod.merge(hb, hbmod.Handback(status="partial", next="session hit max_steps; continue from findings"))
                break
            st = ad.step(prompt, sid if ad.resumable else None, choice.model, cfg.step_turns, cwd)
            store.record(job, choice.provider, choice.model or "", billable(st.usage, cfg.cache_weight), st.usage.context_tokens)
            ob = over_budget(cfg, store, job, choice.provider)
            if ob:
                store.set(job, state=ob[0], reason=ob[1], handback=(hb or hbmod.Handback()).render())
                return "blocked" if ob[0] == "blocked" else "halted"
            if st.error:
                errors += 1
                if errors >= 2:
                    store.set(job, state="failed", reason=f"adapter error twice: {st.error}", handback=(hb or hbmod.Handback()).render())
                    return "failed"
                prompt = "The last step failed with an error. Continue toward the goal."
                continue
            errors = 0
            sid = st.session_id or sid
            got = hbmod.parse(st.text)
            if got:
                hb = hbmod.merge(hb, got)
                _outbox(cfg, job, got.needs_human)
                if got.status == "done":
                    ok, out = checker(brief.checks(), cwd, cfg.check_timeout)
                    if ok:
                        store.set(job, state="done", attempts=attempts, handback=hb.render(), reason=out)
                        return "done"
                    attempts += 1
                    fp = fingerprint(out)
                    hb.tried.append(f"attempt {attempts} failed checks: {out.splitlines()[0] if out else ''}")
                    if fp == last_fp:
                        store.set(job, state="blocked", attempts=attempts, handback=hb.render(), reason="same check failure twice: " + out[-400:])
                        return "blocked"
                    if attempts >= brief.max_attempts:
                        store.set(job, state="blocked", attempts=attempts, handback=hb.render(), reason=f"max_attempts={brief.max_attempts}: " + out[-400:])
                        return "blocked"
                    last_fp = fp
                    store.set(job, attempts=attempts)
                    prompt = f"The definition-of-done checks failed:\n{out[-1500:]}\nFix the cause; do not repeat what is listed under tried."
                    continue
                if got.status == "blocked":
                    store.set(job, state="blocked", handback=hb.render(), reason="agent reported blocked: " + got.next[:300])
                    return "blocked"
                if winding:
                    break                                   # handback received after wind-down: new session
            m = state(st.usage.context_tokens, cfg.limits, cfg.headroom)
            if m == HANDOFF or (winding and not got):
                hb = hbmod.merge(hb, got or hbmod.Handback(status="partial", next="context limit reached; continue from findings"))
                break
            if m == WIND_DOWN and not winding:
                winding, prompt = True, hbmod.WIND_DOWN
                continue
            prompt = "Continue."
        store.set(job, handback=hb.render() if hb else "")


def run_next(store: Store, cfg: Config, adapters: dict, cwd_for=lambda brief: brief.get("repo", ""), checker=run_checks) -> tuple[int | None, str]:
    """Start the highest-priority queued job that can run. One job at a time: no agent sprawl."""
    if store.list(("running",)):
        return None, "a job is already running"
    if cfg.stop_file and Path(cfg.stop_file).exists():
        return None, "STOP file present"
    if cfg.gate and cfg.gate():
        return None, f"gate: {cfg.gate()}"
    for r in store.ordered():
        b = json.loads(r["brief"])
        res = run_job(store, r["id"], cfg, adapters, cwd_for(b), checker)
        if res != "waiting":
            return r["id"], res
    return None, "nothing runnable"
