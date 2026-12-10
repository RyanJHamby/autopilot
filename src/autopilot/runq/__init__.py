"""runq: a budget-aware, provider-agnostic queue of bounded agent jobs.

One job = one brief. A job runs as a chain of short sessions on any coding agent CLI (Claude Code, Codex, an open-weights
harness). Each session is metered: past the soft context limit the agent is told to wind down and write a handback; at the
hard limit the session ends and a fresh session starts from the handback alone. Attempts, handoffs and repeated failures are
bounded, so a job cannot loop or sprawl. Budgets are in tokens, per day and per week, and a job only starts when its
reserve fits. Nothing here pushes, merges, posts or spends outside the configured adapter: the trusted pipeline
(kit/runtime/runner.py, apx committer) stays the only writer.
"""
