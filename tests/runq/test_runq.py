import datetime as dt
import json

import pytest

from autopilot.runq import handback as hb
from autopilot.runq.adapters import ClaudeCLI, CodexCLI, CommandCLI, Step
from autopilot.runq.brief import Brief, BriefError, render
from autopilot.runq.budget import Budget
from autopilot.runq.meter import HANDOFF, OK, WIND_DOWN, Limits, Usage, state
from autopilot.runq.runner import Config, run_job, run_next
from autopilot.runq.store import Store

BRIEF = dict(goal="Add a --json flag to the status command", definition_of_done=["$ true"], out_of_scope=["other commands"],
             do_not=["edit CI config"], model_class="code", reserve_tokens=1000)


def cfg(**kw):
    c = Config(limits=Limits(100_000, 250_000), headroom=30_000, step_turns=4, max_steps=10,
               budgets={"fake": Budget(10_000_000, 50_000_000)}, routes={"code": [{"provider": "fake", "model": "m"}],
                                                                     "plan": [{"provider": "fake", "model": "big"}]})
    for k, v in kw.items():
        setattr(c, k, v)
    return c


class Fake:
    """Scripted adapter: each item is (reply_text, context_tokens)."""
    name, resumable = "fake", True

    def __init__(self, script):
        self.script, self.prompts, self.sessions = list(script), [], []

    def step(self, prompt, session_id, model, max_turns, cwd):
        self.prompts.append(prompt)
        self.sessions.append(session_id)
        text, ctx = self.script.pop(0) if self.script else ('{"status":"blocked","next":"script ran out"}', 1000)
        if text == "ERROR":
            return Step(error="boom")
        return Step(text=text, session_id=session_id or f"s{len(self.prompts)}", usage=Usage(ctx, 1000, 0, 200))


DONE = '{"status":"done","done":["flag added"]}'


def ok_checker(cmds, cwd, t):
    return True, "all checks passed"


def test_brief_requires_guardrails():
    with pytest.raises(BriefError) as e:
        Brief.from_dict({"goal": "do something useful", "definition_of_done": [], "out_of_scope": [], "do_not": []})
    assert "definition_of_done" in str(e.value) and "out_of_scope" in str(e.value) and "do_not" in str(e.value)


def test_brief_rejects_unknown_fields():
    with pytest.raises(BriefError):
        Brief.from_dict({**BRIEF, "yolo": True})


def test_render_has_scope_and_rules():
    p = render(Brief.from_dict(BRIEF), handback='{"next":"x"}', attempt=2, session=3)
    assert "# Out of scope" in p and "# Do not" in p and "handback" in p and "attempt 2 of 3" in p


def test_meter_states():
    lim = Limits(100_000, 250_000)
    assert state(50_000, lim) == OK
    assert state(120_000, lim) == WIND_DOWN
    assert state(230_000, lim, headroom=30_000) == HANDOFF


def test_done_on_first_try():
    s = Store(); j = s.add(BRIEF)
    f = Fake([("working", 20_000), (DONE, 30_000)])
    assert run_job(s, j, cfg(), {"fake": f}, checker=ok_checker) == "done"
    assert s.get(j)["state"] == "done"


def test_soft_limit_winds_down_and_hands_off():
    s = Store(); j = s.add(BRIEF)
    f = Fake([("working", 110_000), ('{"status":"partial","findings":["a"],"next":"b"}', 120_000), (DONE, 10_000)])
    assert run_job(s, j, cfg(), {"fake": f}, checker=ok_checker) == "done"
    assert f.prompts[1] == hb.WIND_DOWN
    assert f.sessions[2] is None                                  # fresh session after handoff
    assert '"findings":["a"]' in f.prompts[2]                     # handback carried, not the transcript


def test_hard_limit_forces_handoff_even_without_handback():
    s = Store(); j = s.add(BRIEF)
    f = Fake([("working", 240_000), (DONE, 5_000)])
    assert run_job(s, j, cfg(), {"fake": f}, checker=ok_checker) == "done"
    assert f.sessions[1] is None and "context limit reached" in f.prompts[1]


def test_same_check_failure_twice_blocks():
    s = Store(); j = s.add({**BRIEF, "max_attempts": 5})
    f = Fake([(DONE, 1000), (DONE, 1000), (DONE, 1000)])
    res = run_job(s, j, cfg(), {"fake": f}, checker=lambda c, w, t: (False, "$ pytest\nexit 1\nFAILED test_x in 0.31s"))
    assert res == "blocked" and "same check failure twice" in s.get(j)["reason"]


def test_max_attempts_blocks():
    s = Store(); j = s.add({**BRIEF, "max_attempts": 2})
    outs = iter(["fail A", "fail B", "fail C"])
    f = Fake([(DONE, 1000)] * 3)
    assert run_job(s, j, cfg(), {"fake": f}, checker=lambda c, w, t: (False, next(outs))) == "blocked"
    assert "max_attempts=2" in s.get(j)["reason"]


def test_max_handoffs_blocks():
    s = Store(); j = s.add({**BRIEF, "max_handoffs": 1})
    f = Fake([("w", 240_000), ("w", 240_000), ("w", 240_000)])
    assert run_job(s, j, cfg(), {"fake": f}, checker=ok_checker) == "blocked"
    assert "max_handoffs" in s.get(j)["reason"]


def test_two_adapter_errors_fail():
    s = Store(); j = s.add(BRIEF)
    assert run_job(s, j, cfg(), {"fake": Fake([("ERROR", 0), ("ERROR", 0)])}, checker=ok_checker) == "failed"


def test_budget_holds_job():
    s = Store(); j = s.add({**BRIEF, "reserve_tokens": 5_000})
    c = cfg(budgets={"fake": Budget(4_000, 50_000)})
    assert run_job(s, j, c, {"fake": Fake([])}, checker=ok_checker) == "waiting"
    assert s.get(j)["state"] == "queued" and "tokens left" in s.get(j)["reason"]


def test_no_budget_entry_means_unusable():
    s = Store(); j = s.add(BRIEF)
    assert run_job(s, j, cfg(budgets={}), {"fake": Fake([])}, checker=ok_checker) == "waiting"


def test_stop_file_halts_and_requeues(tmp_path):
    s = Store(); j = s.add(BRIEF)
    stop = tmp_path / "STOP"; stop.write_text("x")
    assert run_job(s, j, cfg(stop_file=str(stop)), {"fake": Fake([(DONE, 1)])}, checker=ok_checker) == "halted"
    assert s.get(j)["state"] == "queued"


def test_gate_blocks_run_next():
    s = Store(); s.add(BRIEF)
    assert run_next(s, cfg(gate=lambda: "work hours"), {"fake": Fake([])}, checker=ok_checker) == (None, "gate: work hours")


def test_owner_pause_stops_at_next_step():
    s = Store(); j = s.add(BRIEF)

    class Pauser(Fake):
        def step(self, *a):
            s.set(j, state="paused")
            return super().step(*a)
    assert run_job(s, j, cfg(), {"fake": Pauser([("w", 1000), (DONE, 1000)])}, checker=ok_checker) == "halted"
    assert s.get(j)["state"] == "paused"


def test_priority_and_aging_order():
    s = Store()
    t0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    old_low = s.add({**BRIEF, "priority": 60}, t=t0)
    new_high = s.add({**BRIEF, "priority": 40}, t=t0 + dt.timedelta(days=5))
    order = [r["id"] for r in s.ordered(t=t0 + dt.timedelta(days=5))]
    assert order == [old_low, new_high]                           # 60 - 5*5 = 35 beats 40


def test_one_job_at_a_time():
    s = Store(); a = s.add(BRIEF); s.add(BRIEF)
    s.set(a, state="running")
    assert run_next(s, cfg(), {"fake": Fake([])}, checker=ok_checker) == (None, "a job is already running")


def test_needs_human_goes_to_outbox(tmp_path):
    s = Store(); j = s.add(BRIEF); box = tmp_path / "outbox.jsonl"
    f = Fake([('{"status":"done","needs_human":["merge PR 7"]}', 1000)])
    run_job(s, j, cfg(outbox=str(box)), {"fake": f}, checker=ok_checker)
    assert json.loads(box.read_text())["needs_human"] == "merge PR 7"


def test_model_routing_by_class():
    s = Store(); j = s.add({**BRIEF, "model_class": "plan"})
    seen = []

    class M(Fake):
        def step(self, prompt, sid, model, mt, cwd):
            seen.append(model)
            return super().step(prompt, sid, model, mt, cwd)
    run_job(s, j, cfg(), {"fake": M([(DONE, 1)])}, checker=ok_checker)
    assert seen == ["big"]


def test_handback_trims_but_keeps_tried():
    h = hb.Handback(findings=["x" * 300] * 40, tried=["approach A failed"])
    out = h.render()
    assert len(out) <= hb.MAX_CHARS and "approach A failed" in out


def test_handback_merge_keeps_failure_memory():
    m = hb.merge(hb.Handback(tried=["A"]), hb.Handback(tried=["B"]))
    assert m.tried == ["A", "B"]


def test_claude_parse_stream_json():
    out = "\n".join([
        json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 10, "cache_read_input_tokens": 90000, "cache_creation_input_tokens": 500}}}),
        json.dumps({"type": "result", "result": DONE, "session_id": "abc", "usage": {"input_tokens": 300, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 90000, "output_tokens": 50}}),
    ])
    st = ClaudeCLI.parse(out)
    assert st.session_id == "abc" and st.usage.context_tokens == 90510 and st.usage.cached_tokens == 90000 and not st.error


def test_claude_argv_resume_and_model():
    a = ClaudeCLI().argv("p", "sid", "sonnet", 4)
    assert a[:3] == ["claude", "-p", "p"] and ["--resume", "sid"] == a[a.index("--resume"):a.index("--resume") + 2] and "sonnet" in a


def test_codex_usage_is_diffed_per_step():
    c = CodexCLI()
    ev = lambda tot: "\n".join([json.dumps({"type": "thread.started", "thread_id": "t1"}),
                                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}),
                                json.dumps({"type": "turn.completed", "usage": tot})])
    s1 = c.parse(ev({"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 10}), None)
    s2 = c.parse(ev({"input_tokens": 5000, "cached_input_tokens": 3000, "output_tokens": 30}), "t1")
    assert s1.session_id == "t1" and s2.usage.context_tokens == 4000 and s2.usage.output_tokens == 20 and s2.usage.cached_tokens == 3000


def test_codex_argv_resume():
    assert CodexCLI().argv("p", "t1", None, 4) == ["codex", "exec", "--json", "resume", "t1", "p"]


def test_command_adapter_template_and_estimate():
    seen = {}

    def fake_run(argv, cwd, timeout, env):
        seen["argv"], seen["env"] = argv, env
        return 0, "out" * 100, ""
    c = CommandCLI("local", ["harness", "--model", "{model}", "--msg", "{prompt}"], runner=fake_run)
    st = c.step("hello world", None, "qwen", 4, "")
    assert seen["argv"] == ["harness", "--model", "qwen", "--msg", "hello world"] and seen["env"]["AGENT_CLASS"] == "AC-3"
    assert st.usage.output_tokens == 75 and c.resumable is False
