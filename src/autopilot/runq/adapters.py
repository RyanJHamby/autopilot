"""Adapters: one small class per agent CLI. Each takes one step (a prompt, optionally resuming a session) and reports the
reply text, the session id and token usage. Adding a provider means adding an adapter here and a route in policy/runq.yaml.
  claude   Claude Code CLI (-p, stream-json, --resume)
  codex    OpenAI Codex CLI (exec --json, exec resume); turn.completed usage is cumulative, so we diff it per step
  command  any harness given as an argv template, for open-weights models (no resume: every step starts fresh from the
           brief and handback, which runq is built for)
Agents run with AGENT_CLASS=AC-3 so the PreToolUse permission hook (admin guardrails) applies its builder rules."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from typing import Protocol

from .meter import Usage


@dataclass
class Step:
    text: str = ""
    session_id: str | None = None
    usage: Usage = field(default_factory=Usage)
    error: str = ""


class Adapter(Protocol):
    name: str
    resumable: bool

    def step(self, prompt: str, session_id: str | None, model: str | None, max_turns: int, cwd: str) -> Step: ...


def _env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env["AGENT_CLASS"] = "AC-3"
    env.update(extra or {})
    return env


def _run(argv: list[str], cwd: str, timeout: int, env: dict) -> tuple[int, str, str]:
    try:
        p = subprocess.run(argv, cwd=cwd or None, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError as e:
        return 127, "", str(e)


class ClaudeCLI:
    name, resumable = "claude", True

    def __init__(self, binary: str = "claude", timeout: int = 1800, extra_args: list[str] | None = None, runner=_run):
        self.binary, self.timeout, self.extra, self.runner = binary, timeout, extra_args or [], runner

    def argv(self, prompt, session_id, model, max_turns):
        a = [self.binary, "-p", prompt, "--output-format", "stream-json", "--verbose", "--max-turns", str(max_turns)]
        if model:
            a += ["--model", model]
        if session_id:
            a += ["--resume", session_id]
        return a + self.extra

    @staticmethod
    def parse(out: str) -> Step:
        s, ctx = Step(), 0
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "assistant":
                u = (ev.get("message") or {}).get("usage") or {}
                ctx = int(u.get("input_tokens", 0)) + int(u.get("cache_read_input_tokens", 0)) + int(u.get("cache_creation_input_tokens", 0))
            elif ev.get("type") == "result":
                s.text = str(ev.get("result", ""))
                s.session_id = ev.get("session_id")
                u = ev.get("usage") or {}
                s.usage = Usage(context_tokens=ctx,
                                input_tokens=int(u.get("input_tokens", 0)) + int(u.get("cache_creation_input_tokens", 0)),
                                cached_tokens=int(u.get("cache_read_input_tokens", 0)),
                                output_tokens=int(u.get("output_tokens", 0)))
                if ev.get("is_error"):
                    s.error = str(ev.get("subtype") or "error")
        if s.session_id is None and not s.error:
            s.error = "no result event"
        return s

    def step(self, prompt, session_id, model, max_turns, cwd):
        rc, out, err = self.runner(self.argv(prompt, session_id, model, max_turns), cwd, self.timeout, _env())
        s = self.parse(out)
        if rc not in (0,) and not s.error:
            s.error = f"exit {rc}: {err[-300:]}"
        return s


class CodexCLI:
    name, resumable = "codex", True

    def __init__(self, binary: str = "codex", timeout: int = 1800, extra_args: list[str] | None = None, runner=_run):
        self.binary, self.timeout, self.extra, self.runner = binary, timeout, extra_args or [], runner
        self.totals: dict[str, dict] = {}

    def argv(self, prompt, session_id, model, max_turns):
        a = [self.binary, "exec", "--json"] + self.extra
        if model:
            a += ["-m", model]
        return a + (["resume", session_id, prompt] if session_id else [prompt])

    def parse(self, out: str, session_id: str | None) -> Step:
        s, last = Step(session_id=session_id), None
        texts = []
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t = ev.get("type")
            if t == "thread.started":
                s.session_id = ev.get("thread_id") or s.session_id
            elif t == "item.completed" and (ev.get("item") or {}).get("type") == "agent_message":
                texts.append(str(ev["item"].get("text", "")))
            elif t == "turn.completed":
                last = ev.get("usage") or {}
            elif t in ("turn.failed", "error"):
                s.error = str(ev.get("message") or ev.get("error") or t)[:300]
        s.text = "\n".join(texts)
        if last is not None:
            prev = self.totals.get(s.session_id or "", {})
            d = {k: int(last.get(k, 0)) - int(prev.get(k, 0)) for k in ("input_tokens", "cached_input_tokens", "output_tokens")}
            self.totals[s.session_id or ""] = last
            # Codex reports cumulative totals; this step's input is an upper bound on the live context (conservative).
            s.usage = Usage(context_tokens=d["input_tokens"], input_tokens=max(0, d["input_tokens"] - d["cached_input_tokens"]),
                            cached_tokens=d["cached_input_tokens"], output_tokens=d["output_tokens"])
        elif not s.error:
            s.error = "no turn.completed event"
        return s

    def step(self, prompt, session_id, model, max_turns, cwd):
        rc, out, err = self.runner(self.argv(prompt, session_id, model, max_turns), cwd, self.timeout, _env())
        s = self.parse(out, session_id)
        if rc != 0 and not s.error:
            s.error = f"exit {rc}: {err[-300:]}"
        return s


class CommandCLI:
    """argv template, e.g. ["aider", "--model", "{model}", "--message", "{prompt}", "--yes"]. Usage is estimated at
    4 characters per token because most open-weights harnesses do not report it."""
    resumable = False

    def __init__(self, name: str, argv: list[str], timeout: int = 1800, runner=_run):
        self.name, self.template, self.timeout, self.runner = name, argv, timeout, runner

    def step(self, prompt, session_id, model, max_turns, cwd):
        argv = [a.replace("{prompt}", prompt).replace("{model}", model or "") for a in self.template]
        rc, out, err = self.runner(argv, cwd, self.timeout, _env())
        est_in, est_out = len(prompt) // 4, len(out) // 4
        return Step(text=out, session_id=None, usage=Usage(context_tokens=est_in + est_out, input_tokens=est_in, output_tokens=est_out),
                    error="" if rc == 0 else f"exit {rc}: {err[-300:]}")


def build(cfg: dict) -> dict[str, Adapter]:
    out: dict[str, Adapter] = {}
    for name, a in (cfg.get("adapters") or {}).items():
        if not a.get("enabled"):
            continue
        kind = a.get("kind", name)
        if kind == "claude":
            out[name] = ClaudeCLI(a.get("binary", "claude"), int(a.get("timeout", 1800)), a.get("extra_args"))
        elif kind == "codex":
            out[name] = CodexCLI(a.get("binary", "codex"), int(a.get("timeout", 1800)), a.get("extra_args"))
        elif kind == "command":
            out[name] = CommandCLI(name, list(a["argv"]), int(a.get("timeout", 1800)))
    return out
