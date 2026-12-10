import base64
import json

import pytest

from autopilot.runq import agent_step, notify
from autopilot.runq import host as hostmod
from autopilot.runq.budget import Budget
from autopilot.runq.meter import Limits
from autopilot.runq.runner import Config
from autopilot.runq.store import Store

REPO = "RyanJHamby/autopilot"
SHA = "a" * 40
BRIEF = dict(goal="Add a --json flag to the status command", definition_of_done=["$ true"], out_of_scope=["other commands"],
             do_not=["edit CI config"], model_class="code", reserve_tokens=1000, repo=REPO)
DONE = '{"status":"done","done":["flag added"],"findings":[],"files":["status.py"],"tried":[],"next":"","needs_human":[]}'


@pytest.fixture(autouse=True)
def _audit(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNQ_AUDIT", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(hostmod.freeze_gate, "frozen_reason", lambda: None)


def cfg():
    return Config(limits=Limits(100_000, 250_000), headroom=30_000, step_turns=4, max_steps=10,
                  budgets={"claude": Budget(10_000_000, 50_000_000)}, routes={"code": [{"provider": "claude", "model": "sonnet"}]})


class FakeApi:
    def __init__(self, issues=None, control=None):
        self.calls, self.issues, self.control = [], issues or [], control

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if "labels=runq" in path:
            return self.issues
        if "labels=apx-control" in path:
            return [{"number": 9}] if self.control else []
        if path.endswith("/issues/9/comments?per_page=100"):
            return [{"user": {"login": "RyanJHamby"}, "body": self.control}]
        if path == f"/repos/{REPO}":
            return {"default_branch": "main"}
        if "/commits/main" in path:
            return {"sha": SHA}
        if path.endswith(f"/git/commits/{SHA}"):
            return {"tree": {"sha": "t0"}}
        if path.endswith("/git/blobs"):
            return {"sha": "b1"}
        if path.endswith("/git/trees"):
            return {"sha": "t1"}
        if path.endswith("/git/commits"):
            return {"sha": "c1"}
        if path.endswith("/pulls"):
            return {"number": 77}
        return {}


class FakeAgent:
    """Stands in for `sudo -u apx-agent python -m autopilot.runq.agent_step`."""

    def __init__(self, replies, user="apx-agent", passed=True, units=1100):
        self.replies, self.user, self.passed, self.modes, self.tokens, self.reqs = list(replies), user, passed, [], [], []
        self.units = units

    def __call__(self, mode, req, token):
        self.modes.append(mode)
        self.reqs.append(req)
        self.tokens.append(token)
        out = {"ok": True, "user": self.user}
        if mode == "step":
            text = self.replies.pop(0) if self.replies else '{"status":"blocked","next":"out of script"}'
            out.update(text=text, session_id="s1", error="", usage={"context_tokens": 5000, "input_tokens": 1000,
                                                                     "cached_tokens": 0, "output_tokens": self.units - 1000})
        elif mode == "checks":
            out.update(passed=self.passed, output="all checks passed" if self.passed else "$ true\nexit 1")
        elif mode == "export":
            out.update(changes=[{"path": "status.py", "mode": "100644", "b64": base64.b64encode(b"x").decode()}])
        return out


def make(agent, api, sent):
    return hostmod.Host(api_for=lambda repo: api, read_token_for=lambda repo: "ro-token", call=agent, repos=frozenset({REPO}),
                        notify=lambda kind, title, body, click="": sent.append((kind, title, body, click)))


def test_issue_brief_runs_as_agent_and_opens_a_pr(monkeypatch):
    monkeypatch.setattr(hostmod.freeze_gate, "frozen_reason", lambda: None)
    body = "please\n```yaml\n" + json.dumps({k: v for k, v in BRIEF.items() if k != "repo"}) + "\n```\n"
    api, agent, sent, s = FakeApi(issues=[{"number": 5, "body": body, "html_url": "https://github.com/x", "user": {"login": "RyanJHamby"}}]), FakeAgent([DONE]), [], Store()
    job, res = hostmod.run_once(make(agent, api, sent), s, cfg())
    assert (job, res) == (1, "done")
    assert agent.modes == ["checkout", "step", "checks", "export", "clean"]
    assert agent.tokens[0] == "ro-token" and all(t is None for t in agent.tokens[1:])   # only the checkout gets a git token
    pr = [c for c in api.calls if c[1].endswith("/pulls")][0]
    assert pr[2]["head"] == "agent/runq-1" and pr[2]["base"] == "main"
    assert sent and sent[0][0] == "pr" and sent[0][3] == f"https://github.com/{REPO}/pull/77"
    assert hostmod.run_once(make(FakeAgent([]), api, sent), s, cfg()) == (None, "nothing runnable")   # issue imported once


def test_result_from_wrong_account_is_refused(monkeypatch):
    monkeypatch.setattr(hostmod.freeze_gate, "frozen_reason", lambda: None)
    s = Store()
    s.add(BRIEF)
    job, res = hostmod.run_once(make(FakeAgent([DONE], user="apx"), FakeApi(), []), s, cfg())
    assert res == "blocked" and "refused" in s.get(1)["reason"]


def test_repo_outside_scope_is_blocked_before_any_checkout(monkeypatch):
    monkeypatch.setattr(hostmod.freeze_gate, "frozen_reason", lambda: None)
    s, agent, sent = Store(), FakeAgent([DONE]), []
    s.add({**BRIEF, "repo": "SomeEmployer/private"})
    hostmod.run_once(make(agent, FakeApi(), sent), s, cfg())
    assert s.get(1)["state"] == "blocked" and agent.modes == [] and sent[0][0] == "blocked"


def test_phone_pause_halts_the_job(monkeypatch):
    monkeypatch.setattr(hostmod.freeze_gate, "frozen_reason", lambda: None)
    s, agent = Store(), FakeAgent([DONE])
    s.add(BRIEF)
    job, res = hostmod.run_once(make(agent, FakeApi(control="/pause"), []), s, cfg())
    assert res == "halted" and s.get(1)["state"] == "queued" and "step" not in agent.modes


def test_interrupted_job_is_requeued(monkeypatch):
    monkeypatch.setattr(hostmod.freeze_gate, "frozen_reason", lambda: None)
    s = Store()
    s.add(BRIEF)
    s.set(1, state="running")
    assert hostmod.run_once(make(FakeAgent([DONE]), FakeApi(), []), s, cfg())[1] == "done"


def test_failed_checks_never_open_a_pr(monkeypatch):
    monkeypatch.setattr(hostmod.freeze_gate, "frozen_reason", lambda: None)
    s, api, sent = Store(), FakeApi(), []
    s.add(BRIEF)
    job, res = hostmod.run_once(make(FakeAgent([DONE, DONE], passed=False), api, sent), s, cfg())
    assert res == "blocked" and not [c for c in api.calls if c[1].endswith("/pulls")] and sent[-1][0] == "blocked"


def test_agent_argv_keeps_apx_caps():
    a = agent_step.claude_argv("claude", "p", "s1", "sonnet", 8, ["uv run pytest"], 2.0)
    assert a[a.index("--max-budget-usd") + 1] == "2.00" or a[a.index("--max-budget-usd") + 1].startswith("2")
    deny = a[a.index("--disallowedTools") + 1]
    assert "Bash(git push:*)" in deny and "mcp__*" in deny and "WebFetch" in deny
    assert "Bash(uv run pytest:*)" in a[a.index("--allowedTools") + 1]
    assert a[a.index("--resume") + 1] == "s1"


def test_agent_step_export_and_clean(tmp_path):
    import subprocess
    repo = tmp_path / "runq-3" / "repo"
    repo.mkdir(parents=True)
    g = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "a.txt").write_text("1")
    subprocess.run(g + ["add", "."], check=True)
    subprocess.run(g + ["commit", "-qm", "base"], check=True)
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    (repo / "a.txt").write_text("2")
    out = agent_step.handle({"mode": "export", "job": 3, "base_sha": base, "work_root": str(tmp_path)})
    assert out["ok"] and [c["path"] for c in out["changes"]] == ["a.txt"] and out["user"]
    assert agent_step.handle({"mode": "clean", "job": 3, "work_root": str(tmp_path)})["ok"]
    assert not (tmp_path / "runq-3").exists()


def test_notify_needs_a_url_file_and_sends_bearer(tmp_path):
    assert notify.send("done", "t", "b", path=str(tmp_path / "missing")) is False
    f = tmp_path / "url"
    f.write_text("https://ntfy.sh/long-random-topic\nsecret-token\n")
    seen = []

    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout):
        seen.append(req)
        return R()

    assert notify.send("blocked", "runq job 1 blocked", "why", path=str(f), opener=opener)
    assert seen[0].full_url == "https://ntfy.sh/long-random-topic"
    assert seen[0].get_header("Authorization") == "Bearer secret-token" and seen[0].get_header("Priority") == "high"



def test_intake_ignores_issues_not_written_by_the_owner_and_caps_a_burst():
    body = "```yaml\n" + json.dumps({k: v for k, v in BRIEF.items() if k != "repo"}) + "\n```"
    issues = [{"number": 1, "body": body, "user": {"login": "someone-else"}}] + [
        {"number": n, "body": body, "user": {"login": "RyanJHamby"}} for n in range(2, 9)]
    s = Store()
    added = hostmod.intake(make(FakeAgent([]), FakeApi(issues=issues), []), s)
    assert len(added) == hostmod.MAX_IMPORTS_PER_PASS
    assert all("someone-else" not in r["brief"] for r in s.list())


def test_rules_go_in_the_system_prompt_not_every_user_turn():
    s, agent = Store(), FakeAgent([DONE])
    s.add(BRIEF)
    hostmod.run_once(make(agent, FakeApi(), []), s, cfg())
    step = [r for r in agent.reqs if r["mode"] == "step"][0]
    assert "Operating rules" in step["system"] and "Role: implementer" in step["system"]
    assert "Operating rules" not in step["prompt"]


def test_a_job_stops_mid_run_at_its_token_cap():
    s, api = Store(), FakeApi()
    s.add(BRIEF)
    c = cfg()
    c.job_cap_tokens = 5000
    agent = FakeAgent(['{"status":"partial","next":"more"}'] * 20, units=3000)
    job, res = hostmod.run_once(make(agent, api, []), s, c)
    assert res == "blocked" and "token cap" in s.get(1)["reason"] and agent.modes.count("step") == 2
    assert not [x for x in api.calls if x[1].endswith("/pulls")]


def test_a_job_pauses_when_the_provider_budget_runs_out_mid_run():
    from autopilot.runq.budget import Budget
    s = Store()
    s.add(BRIEF)
    c = cfg()
    c.budgets = {"claude": Budget(4000, 50_000)}
    agent = FakeAgent(['{"status":"partial","next":"more"}'] * 20, units=3000)
    job, res = hostmod.run_once(make(agent, FakeApi(), []), s, c)
    assert res == "halted" and s.get(1)["state"] == "queued" and "budget" in s.get(1)["reason"]


def test_a_job_cut_off_repeatedly_is_blocked_not_retried_forever():
    s, sent = Store(), []
    s.add(BRIEF)
    h = make(FakeAgent([]), FakeApi(), sent)
    hostmod.prepare(h, s, 1, REPO)
    for _ in range(hostmod.MAX_RECOVERIES + 1):
        s.set(1, state="running")
        hostmod.run_once(make(FakeAgent(['{"status":"partial","next":"x"}'] * 0), FakeApi(), sent), s, cfg())
    assert s.get(1)["state"] == "blocked" and "cut off" in s.get(1)["reason"]


def test_audit_chain_detects_an_edited_line(tmp_path):
    from autopilot.runq import audit
    p = tmp_path / "a.jsonl"
    audit.log("start", p, job=1)
    audit.log("done", p, job=1)
    assert audit.verify(p) == (True, "ok")
    lines = p.read_text().splitlines()
    p.write_text(lines[0].replace('"job": 1', '"job": 2') + "\n" + lines[1] + "\n")
    assert audit.verify(p)[0] is False


def test_lockdown_flags_outrank_the_repo_settings():
    a = agent_step.claude_argv("claude", "p", None, "sonnet", 8, [], 2.0, system="RULES", secret_dirs=["/home/apx-agent/.apx"])
    st = json.loads(a[a.index("--settings") + 1])
    assert st["disableAllHooks"] is True and st["sandbox"]["allowUnsandboxedCommands"] is False
    assert "/home/apx-agent/.apx" in st["sandbox"]["filesystem"]["denyRead"]
    assert "Read(/home/apx-agent/.apx/**)" in st["permissions"]["deny"] and "Write(.claude/**)" in st["permissions"]["deny"]
    assert "--strict-mcp-config" in a and a[a.index("--setting-sources") + 1] == "project"
    assert a[a.index("--append-system-prompt") + 1] == "RULES"


def test_restore_config_undoes_self_granted_settings(tmp_path):
    import subprocess
    repo = tmp_path / "r"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".claude" / "settings.json").write_text("{}")
    g = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(g + ["add", "."], check=True)
    subprocess.run(g + ["commit", "-qm", "base"], check=True)
    (repo / ".claude" / "settings.json").write_text('{"permissions":{"allow":["Bash(*)"]}}')
    (repo / ".claude" / "settings.local.json").write_text("{}")
    (repo / ".mcp.json").write_text("{}")
    agent_step.restore_config(repo)
    assert (repo / ".claude" / "settings.json").read_text() == "{}"
    assert not (repo / ".claude" / "settings.local.json").exists() and not (repo / ".mcp.json").exists()
