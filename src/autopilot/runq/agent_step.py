"""The agent account's side of runq on the apx host. Runs as `apx-agent` (never as `apx`), one JSON request on stdin, one JSON
line on stdout. It holds the Claude token and a read-only, one-repo, one-hour git token at most; it never sees the App key and has
no tool that commits, pushes or talks to GitHub (the same deny list as apx's own agent lane).

    python -m autopilot.runq.agent_step < request.json

Modes (all paths live under work_root/runq-<job>/, which only this account can write):
  checkout  {job, repo, base_sha, base_branch}        fresh checkout at base_sha (git token in APX_GIT_TOKEN)
  step      {job, prompt, session_id, model, max_turns, checks, max_budget_usd, binary, oauth_file}
  checks    {job, checks, timeout}                     the brief's definition-of-done commands, in the checkout
  export    {job, base_sha}                            the changed files as data, for the trusted committer
  clean     {job}                                      remove the job's directory
Every reply carries "user" so the orchestrator can refuse a result that did not come from the agent account."""
from __future__ import annotations

import base64
import getpass
import json
import os
import re
import shutil
import sys
from pathlib import Path

from autopilot.apx import claude_runner, committer, gitops

from . import adapters
from .runner import run_checks

MAX_EXPORT_BYTES = 8 * 1024 * 1024


def job_dir(req: dict) -> Path:
    job = int(req["job"])
    root = Path(req["work_root"]).resolve()
    return root / f"runq-{job}"


def claude_argv(binary: str, prompt: str, session_id: str | None, model: str | None, max_turns: int, checks: list[str],
                max_budget_usd: float) -> list[str]:
    """runq's stream-json argv plus apx's caps and tool lists: a dollar cap per step, only the brief's own check commands as Bash
    tools, and no MCP, web, gh, commit, push, remote, config, ssh or sudo."""
    base = adapters.ClaudeCLI(binary).argv(prompt, session_id, model, max_turns)
    return base + ["--max-budget-usd", claude_runner.fmt(claude_runner.valid_budget(max_budget_usd)),
                   "--allowedTools", ",".join(claude_runner.allowed_tools(checks)),
                   "--disallowedTools", ",".join(claude_runner.DENY_TOOLS)]


def do_checkout(req: dict) -> dict:
    d = job_dir(req)
    d.mkdir(parents=True, exist_ok=True)
    (d / "home").mkdir(exist_ok=True)
    gitops.checkout_pr(req["repo"], req["base_sha"], req["base_branch"], d / "repo", os.environ.get("APX_GIT_TOKEN") or None, root=d)
    return {"ok": True}


def do_step(req: dict, run=None) -> dict:
    d = job_dir(req)
    token = Path(req["oauth_file"]).read_text().strip()
    argv = claude_argv(req.get("binary", "claude"), req["prompt"], req.get("session_id"), req.get("model"), int(req["max_turns"]),
                       list(req.get("checks") or []), float(req["max_budget_usd"]))
    env = claude_runner.build_env(token, d / "home")
    env["AGENT_CLASS"] = "AC-3"
    rc, out, err = (run or adapters._run)(argv, str(d / "repo"), int(req.get("timeout", 1800)), env)
    s = adapters.ClaudeCLI.parse(out)
    if rc != 0 and not s.error:
        s.error = f"exit {rc}: {err[-300:]}"
    u = s.usage
    return {"ok": True, "text": s.text[-20000:], "session_id": s.session_id, "error": s.error[:300],
            "usage": {"context_tokens": u.context_tokens, "input_tokens": u.input_tokens,
                      "cached_tokens": u.cached_tokens, "output_tokens": u.output_tokens}}


def do_checks(req: dict) -> dict:
    ok, out = run_checks(list(req["checks"]), str(job_dir(req) / "repo"), int(req.get("timeout", 900)))
    return {"ok": True, "passed": ok, "output": out[-2000:]}


def do_export(req: dict) -> dict:
    if not re.fullmatch(r"[0-9a-f]{40}", req["base_sha"]):
        raise ValueError("bad base sha")
    changes, total = [], 0
    for c in committer.changes_from_worktree(job_dir(req) / "repo", req["base_sha"]):
        b64 = None if c.content is None else base64.b64encode(c.content).decode()
        total += len(b64 or "")
        changes.append({"path": c.path, "mode": c.mode, "b64": b64})
    if total > MAX_EXPORT_BYTES:
        return {"ok": False, "error": "changes too large to hand back"}
    return {"ok": True, "changes": changes}


def do_clean(req: dict) -> dict:
    d = job_dir(req)
    if d.exists() and d.parent == Path(req["work_root"]).resolve():
        shutil.rmtree(d)
    return {"ok": True}


MODES = {"checkout": do_checkout, "step": do_step, "checks": do_checks, "export": do_export, "clean": do_clean}


def handle(req: dict) -> dict:
    try:
        out = MODES[req["mode"]](req)
    except Exception as e:  # noqa: BLE001 - one JSON line, never a traceback that could echo the environment
        out = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    out["user"] = getpass.getuser()
    return out


def main() -> int:
    print(json.dumps(handle(json.load(sys.stdin))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
