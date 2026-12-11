# runq on the apx host (always-on background agents)

runq ([src/autopilot/runq](../src/autopilot/runq)) is the budget-aware queue of bounded agent jobs. This page puts it on the same
always-on Linux host as apx ([apx-linux-host.md](apx-linux-host.md)), so jobs run while your laptop sleeps. Nothing new is trusted:
runq reuses apx's accounts, egress lanes, release tree and App.

## How it is built, and why

What solo builders who run coding agents around the clock tend to converge on, checked 2026-12-10, and what this adopts:

| Pattern | Here |
|---|---|
| A small always-on box, a dedicated non-admin account, headless `claude -p` under a scheduler rather than a tmux session someone babysits | systemd oneshot + timer (`runq.service`, `runq.timer`), the same shape as `apx.timer` |
| Work arrives as written tasks and leaves as PRs a human reviews from the phone | briefs (`runq add`, or an owner-created issue labelled `runq`), each finished job becomes a PR on `agent/runq-<id>` |
| The agent cannot push, merge or reach the network beyond what it needs | the model runs as `apx-agent` (egress: GitHub and the model API only), with apx's tool deny list (no `gh`, commit, push, MCP, web) and a dollar cap per step; the orchestrator opens the PR through the git data API, so the commit is App-made and signed |
| Reusable per-task instructions instead of re-explaining in every prompt | the repo's own CLAUDE.md/AGENTS.md (loaded as project settings) plus a short role file per model class (`runq/roles/`) and the operating rules, sent once as an appended system prompt, which is a stable, cached prefix |
| Cheap model by default, strong model only when the task needs it | routes: `chore` -> Haiku, `code` -> Sonnet, `plan` -> Opus; intake and brief validation use no model at all |
| Push notifications to the phone | ntfy (one HTTPS POST per event; orchestrator lane only) |
| Kill switches you can hit from a phone | `/pause` on the repo's `apx-control` issue (shared with apx), `runq stop-all` / `runq off` over SSH |
| Subscription, not metered API, while it fits | Claude's support page says `claude -p` and the Agent SDK signed in with a plan still draw from the plan's limits; the change announced for June 15, 2026 is paused ([Anthropic support](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan)). Keep extra usage off in your Claude account so a limit stops work instead of billing. |

Deliberately not adopted: parallel agents (runq runs one job at a time: no sprawl, one budget line to watch), a web dashboard, a
second executor next to apx, and Codex or local models on this host (the exec lane allows only `api.anthropic.com`; adding
`api.openai.com` is a one-line change in `fabric/firewall.py` when you want it, and Codex then needs its own key on `apx-agent`).

One pass of `runq host-run`:
1. Imports new briefs from open issues labelled `runq` that **you** created, in repos apx is installed on and allowed to touch
   (`planner.ALLOWED_REPOS`; no employer or third-party repo can be named). Each issue is imported once; nothing is posted back.
2. Requeues a job a previous pass left `running` (timeout, reboot), so it resumes from its handback.
3. Stops if the STOP file exists, the work-hours freeze is on, or the repo is paused from the phone.
4. Picks the highest-priority job that has budget, checks the repo out once as `apx-agent` (read-only, one-repo, one-hour token),
   then runs runq's session loop: 100K soft limit (wind-down), 250K hard limit (handoff to a fresh session), bounded attempts.
5. When the agent reports done and the definition-of-done commands pass (run as `apx-agent`), opens a PR and notifies you.
   Blocked or failed jobs notify you too. Nothing merges: you merge.

## Setup (once, on the host, as your admin account)

Prerequisites: apx's host is bootstrapped and its doctor is green (`apx-agent` exists, holds `~/.apx/claude-oauth`, and has
`claude`, bubblewrap and socat). The PRs that add runq are merged and the host runs a release that includes them.

1. **Phone notifications.** Install the ntfy app and subscribe to a topic with a long random name (it is the password on ntfy.sh):
   ```
   T="runq-$(openssl rand -hex 16)"; echo "subscribe to: $T"
   printf 'https://ntfy.sh/%s\n' "$T" | sudo install -m 600 -o apx -g apx /dev/stdin /home/apx/.apx/runq-notify-url
   ```
   Then let the orchestrator reach it (sandbox lanes never can) and install the units:
   `sudo ADMIN_USER=$USER NOTIFY_HOST=ntfy.sh DNS_UPSTREAM=<as before> bash deploy/linux/bootstrap.sh`
2. **Budgets.** Copy the defaults and set real numbers. Tokens are counted as uncached input + output + 10% of cached reads:
   ```
   sudo -u apx cp /srv/apx/current/src/autopilot/runq/defaults.yaml /home/apx/.apx/runq.yaml
   sudoedit -u apx /home/apx/.apx/runq.yaml     # budgets.claude day/week; leave codex and local disabled on this host
   ```
   Optional `/home/apx/.apx/runq.env`: `RUNQ_STEP_BUDGET_USD=2` (the CLI's own per-step cap, in API-equivalent dollars).
3. **Dry check.** `runq budget` must list `claude`; `runq ls` must print nothing. Queue a tiny brief:
   ```yaml
   # /tmp/hello.yaml
   repo: RyanJHamby/autopilot
   goal: Add one sentence to docs/runq-host.md saying the first host job ran
   definition_of_done: ["$ test -f docs/runq-host.md"]
   out_of_scope: ["any other file"]
   do_not: ["touch src/ or tests/"]
   model_class: chore
   reserve_tokens: 20000
   ```
   `runq add /tmp/hello.yaml`, then `sudo systemctl start runq.service; runq log`. Expect a PR on `agent/runq-1` and a phone ping.
4. **Turn it on:** `runq on` (enables the timer). Off again: `runq off`.

## Using it

- Queue from the phone: open an issue in the target repo, label it `runq`, and put the brief in a ```yaml block (same fields as
  above; `repo` is ignored and set to the issue's repo). A rejected brief pings you with the reason.
- Queue from a shell: `runq add brief.yaml`. Look: `runq ls`, `runq show ID`, `runq budget`, `runq log`.
- Stop one job: `runq pause ID` / `resume ID` / `stop ID`. Stop everything: `runq stop-all` (a running job halts at its next step;
  `runq start-all` lifts it), or `/pause` on the repo's `apx-control` issue from the GitHub app, or `runq off`.
- A PR from runq is an ordinary agent PR: apx's guard and checks run on it, and only you merge.

## Safety: what is enforced in code, and what is only asked of the model

Anything only written in a prompt is a request, so every limit that matters is also enforced outside the model:

| Control | Enforced by |
|---|---|
| Which repos | `ALLOWED_REPOS` and the App's installations; checked before any checkout |
| Who can queue work | owner-created issues only (API filter and a second check of the author), at most 3 imports per pass and 10 open jobs |
| What the model can touch | runs as `apx-agent` (no App key, read-only one-hour token only during checkout); egress lane: GitHub and `api.anthropic.com` only |
| Tools | `--allowedTools` (file tools, `git status/diff/log`, the brief's own check commands) and apx's deny list (MCP, web, `gh`, commit, push, remote, config, ssh, sudo) |
| Repo config cannot widen any of that | `--settings` outranks the repo's `.claude/settings.json`: hooks off, sandbox forced with no unsandboxed fallback, token directory unreadable, `.claude/`, `.mcp.json`, `CLAUDE.md`, `AGENTS.md`, `.github/` not editable; `--strict-mcp-config`; `.claude/` and `.mcp.json` reset to the checked-out commit before every step |
| Spend | per provider day/week budgets checked after every step (the job pauses when the window is used up), a per-job cap (`job_cap_tokens`), `--max-budget-usd` per step, extra usage off in your Claude account |
| Context | at 100K live context the agent is told to wind down; if it does not hand back, the session ends anyway; a handoff happens before 250K (headroom 30K); Claude Code's own auto-compact at 200K is the backstop inside a step |
| Loops | max steps per session, attempts, handoffs, the same check failure twice, two adapter errors in a row, and at most 2 recoveries from a cut-off pass |
| Output | a PR only, opened by the orchestrator; apx's guard and checks run on it; only you merge |
| Audit | `~/.apx/runq/audit.jsonl` (apx-only, hash-chained; `runq audit` verifies it) plus per-step spend in the queue database |

Asked of the model only (the role file and rules in the system prompt): staying inside the goal and out-of-scope lists, not
repeating failed approaches, writing a compact handback. If it ignores them, the controls above still bound what it can do.

Risks that remain:
- **The definition-of-done checks run code the agent wrote** (tests, scripts). A "done" is a signal to open a PR, not proof; apx's
  CI on the PR and your review are the real gate.
- **Prompt injection through repo content.** Your own repos are the only inputs, but a file, a dependency's README or a test fixture
  can still carry instructions. With no web, no MCP, no write token and egress limited to GitHub and the model API, the realistic
  worst case is a bad PR, or code in a test that reads the Claude token through a path the sandbox misses and sends it to GitHub
  with an attacker's token planted in the content. Rotate the token (`claude setup-token`) if a PR ever looks hostile.
- **Shared kernel.** `apx-agent` and `apx` share the host kernel; a local privilege escalation could reach the App key. Stage 2 in
  apx-linux-host.md (rootless podman or gVisor per job) is the answer if that risk ever matters.
- **Issue bodies can be edited by anyone with write access** after you create them. You are the only collaborator; each issue is
  imported once, when first seen.

## What is verified

Unit tests (`tests/runq/test_host.py`) cover the whole pass with a fake agent account and a fake GitHub: the issue brief is
imported once, only the checkout gets a git token, a result from the wrong account is refused, an out-of-scope repo is blocked
before any checkout, the phone pause halts the job, failed checks never open a PR, an interrupted job is requeued, and the agent's
argv keeps apx's caps and lockdown settings, budgets and the job cap stop a job mid-run, intake ignores other authors and caps a
burst, repeated cut-offs block a job, rules travel in the system prompt, and an edited audit line breaks the chain. **Not verified:** nothing here has run on the real host yet, under real systemd or the real `claude` CLI.
The first real job (step 3 above) is that test.
