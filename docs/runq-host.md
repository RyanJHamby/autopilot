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

## What is verified

Unit tests (`tests/runq/test_host.py`) cover the whole pass with a fake agent account and a fake GitHub: the issue brief is
imported once, only the checkout gets a git token, a result from the wrong account is refused, an out-of-scope repo is blocked
before any checkout, the phone pause halts the job, failed checks never open a PR, an interrupted job is requeued, and the agent's
argv keeps apx's caps. **Not verified:** nothing here has run on the real host yet, under real systemd or the real `claude` CLI.
The first real job (step 3 above) is that test.
