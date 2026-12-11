import json

from autopilot.runq.adapters import ClaudeCLI, CodexCLI, CommandCLI

DONE = '{"status":"done","done":["flag added"]}'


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
