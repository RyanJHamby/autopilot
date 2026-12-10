"""runq on the apx host: the queue runs as `apx`, every model step and every check runs as `apx-agent`, and the result lands as a PR.

Same split as apx's own agent lane, reusing its pieces rather than adding a second executor:
  apx (orchestrator)  holds the App key; mints a read-only, one-repo token for the checkout; opens the PR through the git data API
                      (committer.py), so commits are made and signed by the App and nobody re-signs anything.
  apx-agent           holds the Claude token; runs `claude -p` with apx's tool deny list and a dollar cap per step (agent_step.py);
                      its egress lane reaches only GitHub and the model API.
Work enters as a brief (`runq add`, or an owner-created issue labelled `runq` whose body has a ```yaml brief block). Repos are limited
to apx's ALLOWED_REPOS and its installations, so employer or third-party repos cannot be targeted. Gates: the work-hours freeze, the
STOP file, and apx's phone pause (`/pause` on the repo's `apx-control` issue). Notifications go to ntfy (notify.py).

    python -m autopilot.runq.cli host-run       # one pass: import issue briefs, run at most one job (the systemd timer calls this)"""
from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import yaml

from autopilot.apx import committer, freeze_gate, planner
from autopilot.apx.github import GitHubError
from autopilot.apx.runas import Launcher
from autopilot.apx.sandbox import run_in_sandbox

from . import audit, notify
from .brief import RULES, Brief, BriefError
from .meter import Usage
from .runner import Config, run_job
from .step import Step
from .store import Store

HOST_SCHEMA = """
create table if not exists host(job integer primary key, repo text not null, base_sha text not null, base_branch text not null,
  pr integer, recoveries integer not null default 0);
create table if not exists intake(source text primary key, job integer not null);
"""
INTAKE_LABEL = "runq"
YAML_BLOCK = re.compile(r"```ya?ml\n(.*?)```", re.S)
MAX_IMPORTS_PER_PASS = 3          # a burst of labelled issues cannot flood the queue
MAX_OPEN_JOBS = 10                # queued + paused + running; intake stops above this
MAX_RECOVERIES = 2                # a job cut off this many times (timeout, OOM, reboot) is blocked instead of retried forever
ROLES = Path(__file__).with_name("roles")


def system_prompt(model_class: str) -> str:
    """The per-class role plus the operating rules, sent as an appended system prompt: identical across steps, sessions and
    jobs of a class, so it is a cached prefix instead of being repeated in every user turn."""
    role = ROLES / f"{model_class}.md"
    return (role.read_text().strip() + "\n\n" if role.is_file() else "") + RULES


class HostError(RuntimeError):
    pass


@dataclasses.dataclass
class Host:
    api_for: object                 # repo -> Api with the App's write token (orchestrator only)
    read_token_for: object          # repo -> read-only, one-repo token for the agent's checkout
    call: object                    # (mode, req, token) -> dict, run as the agent account
    repos: frozenset                # repos runq may touch: ALLOWED_REPOS & installations
    owner: str = "RyanJHamby"
    agent_user: str = "apx-agent"
    oauth_file: str = ""
    binary: str = "claude"
    step_budget_usd: float = 2.0    # --max-budget-usd per step, on top of runq's token budgets
    notify: object = notify.send

    def agent(self, mode: str, req: dict, token: str | None = None) -> dict:
        res = self.call(mode, {"mode": mode, **req}, token)
        if res.get("user") != self.agent_user:
            return {"ok": False, "error": f"agent step ran as {res.get('user')!r}, expected {self.agent_user!r}; refused"}
        return res


def sandbox_call(launcher: Launcher, *, python: str, code_dir: str, home: str, work_root: str):
    def call(mode: str, req: dict, token: str | None) -> dict:
        return run_in_sandbox(launcher, {**req, "work_root": work_root}, token, python=python, code_dir=code_dir, home=home,
                              module="autopilot.runq.agent_step", timeout=3600)
    return call


class SandboxClaude:
    """runq adapter whose steps run as the agent account inside this job's checkout."""
    name, resumable = "claude", True

    def __init__(self, host: Host, job: int, checks: list[str], system: str = ""):
        self.host, self.job, self.checks, self.system = host, job, checks, system

    def step(self, prompt, session_id, model, max_turns, cwd) -> Step:
        r = self.host.agent("step", {"job": self.job, "prompt": prompt, "session_id": session_id, "model": model,
                                     "max_turns": max_turns, "checks": self.checks, "max_budget_usd": self.host.step_budget_usd,
                                     "binary": self.host.binary, "oauth_file": self.host.oauth_file, "system": self.system})
        if not r.get("ok"):
            return Step(error=str(r.get("error", "agent step failed"))[:300])
        return Step(text=r.get("text", ""), session_id=r.get("session_id"), usage=Usage(**r.get("usage", {})), error=r.get("error", ""))


def host_row(store: Store, job: int):
    store.db.executescript(HOST_SCHEMA)
    return store.db.execute("select * from host where job=?", (job,)).fetchone()


def prepare(host: Host, store: Store, job: int, repo: str) -> str | None:
    """Checkout once per job, at the default branch's head when the job first runs. Returns an error, else None."""
    if repo not in host.repos:
        return f"repo {repo!r} is not one runq may touch on this host"
    if host_row(store, job):
        return None
    api = host.api_for(repo)
    branch = api("GET", f"/repos/{repo}")["default_branch"]
    sha = api("GET", f"/repos/{repo}/commits/{branch}")["sha"]
    r = host.agent("checkout", {"job": job, "repo": repo, "base_sha": sha, "base_branch": branch}, host.read_token_for(repo))
    if not r.get("ok"):
        return f"checkout failed: {r.get('error')}"
    store.db.execute("insert into host(job, repo, base_sha, base_branch) values (?,?,?,?)", (job, repo, sha, branch))
    store.db.commit()
    return None


def publish(host: Host, store: Store, job: int, brief: Brief) -> str:
    row = host_row(store, job)
    r = host.agent("export", {"job": job, "base_sha": row["base_sha"]})
    if not r.get("ok"):
        return f"export failed: {r.get('error')}"
    import base64
    changes = [committer.FileChange(c["path"], c["mode"], None if c["b64"] is None else base64.b64decode(c["b64"]))
               for c in r.get("changes", [])]
    if not changes:
        return "done with no file changes; nothing to open"
    hb = re.sub(r"`{3,}", "''", store.get(job)["handback"])      # the agent's text cannot close the fence and inject markdown
    body = (f"Opened by runq job {job} on the apx host. Checks passed as `{host.agent_user}`.\n\n**Goal:** {brief.goal}\n\n"
            "**Definition of done:**\n" + "\n".join(f"- {d}" for d in brief.definition_of_done) +
            f"\n\n**Handback (agent's words, untrusted):**\n```\n{hb[:3000]}\n```\n")
    out = committer.commit_and_pr(host.api_for(row["repo"]), row["repo"], row["base_sha"], f"agent/runq-{job}", changes,
                                  message=f"runq job {job}: {brief.goal[:60]}", title=f"runq: {brief.goal[:70]}", body=body,
                                  base_branch=row["base_branch"])
    store.db.execute("update host set pr=? where job=?", (out["pr_number"], job))
    store.db.commit()
    host.agent("clean", {"job": job})
    return f"https://github.com/{row['repo']}/pull/{out['pr_number']}"


def intake(host: Host, store: Store) -> list[int]:
    """Queue briefs from open, owner-created issues labelled `runq`. Each issue is imported once. Nothing is posted back."""
    store.db.executescript(HOST_SCHEMA)
    added = []
    if len(store.list(("queued", "paused", "running"))) >= MAX_OPEN_JOBS:
        return added
    for repo in sorted(host.repos):
        try:
            issues = host.api_for(repo)("GET", f"/repos/{repo}/issues?labels={INTAKE_LABEL}&state=open&creator={host.owner}&per_page=50")
        except (GitHubError, OSError):
            continue
        for i in issues or []:
            if len(added) >= MAX_IMPORTS_PER_PASS:
                return added
            src = f"{repo}#{i['number']}"
            if (i.get("user") or {}).get("login") != host.owner:       # do not trust the API filter alone
                continue
            if "pull_request" in i:
                continue
            if store.db.execute("select 1 from intake where source=?", (src,)).fetchone():
                continue
            m = YAML_BLOCK.search(i.get("body") or "")
            try:
                d = yaml.safe_load(m.group(1)) if m else None
                if not isinstance(d, dict):
                    raise BriefError("no ```yaml brief block in the issue body")
                d["repo"] = repo                       # an issue can only queue work for its own repo
                b = Brief.from_dict(d).to_dict()
            except (BriefError, yaml.YAMLError, TypeError) as e:
                host.notify("blocked", f"runq: brief rejected ({src})", str(e)[:300], click=i.get("html_url", ""))
                audit.log("intake_rejected", source=src, why=str(e)[:300])
                b = None
            jid = store.add(b or {"goal": f"rejected brief from {src}"})
            store.db.execute("insert into intake(source, job) values (?,?)", (src, jid))
            store.db.commit()
            if b is None:
                store.set(jid, state="stopped", reason="brief rejected")
            else:
                added.append(jid)
                audit.log("intake", job=jid, source=src, repo=repo, model_class=b["model_class"], priority=b["priority"])
    return added


def gate_for(host: Host, repo: str):
    def gate():
        return freeze_gate.frozen_reason() or planner.owner_paused(host.api_for(repo), repo, host.owner)
    return gate


def run_once(host: Host, store: Store, cfg: Config) -> tuple[int | None, str]:
    # systemd never starts a oneshot pass while the last one is active, so a job still marked running was cut off (timeout,
    # reboot, OOM). Put it back in the queue; it resumes from its handback in a fresh session.
    store.db.executescript(HOST_SCHEMA)
    for r in store.list(("running",)):
        n = store.db.execute("update host set recoveries = recoveries + 1 where job=? returning recoveries", (r["id"],)).fetchone()
        store.db.commit()
        if n and n[0] > MAX_RECOVERIES:
            store.set(r["id"], state="blocked", reason=f"cut off {n[0]} times (timeout, OOM or reboot); not retrying")
            audit.log("blocked", job=r["id"], why="recoveries")
            host.notify("blocked", f"runq job {r['id']} blocked", "Cut off repeatedly. See: runq show " + str(r["id"]))
        else:
            store.set(r["id"], state="queued", reason="recovered after an interrupted pass")
            audit.log("recovered", job=r["id"])
    intake(host, store)
    if cfg.stop_file and Path(cfg.stop_file).exists():
        return None, "STOP file present"
    if cfg.gate and cfg.gate():
        return None, f"gate: {cfg.gate()}"
    for r in store.ordered():
        brief = Brief.from_dict(json.loads(r["brief"]))
        err = prepare(host, store, r["id"], brief.repo)
        if err:
            store.set(r["id"], state="blocked", reason=err)
            audit.log("blocked", job=r["id"], why=err[:300])
            host.notify("blocked", f"runq job {r['id']} blocked", err[:200])
            return r["id"], "blocked"
        jcfg = dataclasses.replace(cfg, gate=gate_for(host, brief.repo), rules_in_prompt=False)
        checks = brief.checks()

        def checker(cmds, cwd, timeout, _job=r["id"]):
            res = host.agent("checks", {"job": _job, "checks": cmds, "timeout": timeout})
            return bool(res.get("passed")), res.get("output") or res.get("error", "checks did not run")

        audit.log("start", job=r["id"], repo=brief.repo, model_class=brief.model_class)
        res = run_job(store, r["id"], jcfg, {"claude": SandboxClaude(host, r["id"], checks, system_prompt(brief.model_class))}, "", checker)
        reason = store.get(r["id"])["reason"]
        audit.log(res, job=r["id"], why=reason[:300], units=store.job_used(r["id"]))
        if res == "waiting":
            continue
        if res == "done":
            try:
                url = publish(host, store, r["id"], brief)
            except (GitHubError, OSError, ValueError, KeyError) as e:
                url = ""
                store.set(r["id"], state="blocked", reason=f"publish failed: {type(e).__name__}: {str(e)[:200]}")
                res, reason = "blocked", store.get(r["id"])["reason"]
            if url:
                audit.log("published", job=r["id"], result=url)
                host.notify("pr", f"runq job {r['id']} done", f"{brief.goal[:120]}\n{url}", click=url if url.startswith("https://") else "")
        if res in ("blocked", "failed"):
            # owner-written goal and a runner-chosen category only: no agent text or check output leaves the box
            host.notify(res, f"runq job {r['id']} {res}", f"{brief.goal[:120]}\n{reason.split(':')[0][:80]}. Details: runq show {r['id']}")
        return r["id"], res
    return None, "nothing runnable"


def from_apx_env() -> Host:
    """Build a Host from apx.env, exactly as the apx daemon reads it, so there is one place to configure the box."""
    import os

    from autopilot.apx.app_auth import TokenCache
    from autopilot.apx.daemon import Settings

    s = Settings.from_env()
    if not s.agent_user:
        raise HostError("APX_AGENT_USER is not set: runq refuses to run the model as the orchestrator account")
    cache = TokenCache(s.app_id, s.key_path, s.installations)
    return Host(
        api_for=cache.api_for,
        read_token_for=cache.read_token_for,
        call=sandbox_call(Launcher(s.agent_user), python=f"{s.shared_dir}/venv/bin/python", code_dir=s.code_dir(),
                          home=s.agent_home(), work_root=s.agent_work_root()),
        repos=frozenset(planner.ALLOWED_REPOS) & frozenset(s.installations),
        owner=s.owner,
        agent_user=s.agent_user,
        oauth_file=s.oauth_file,
        binary=s.agent_bin(),
        step_budget_usd=float(os.environ.get("RUNQ_STEP_BUDGET_USD", "2")),
    )
