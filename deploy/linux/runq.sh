#!/bin/sh
# runq control for your admin account on the apx host. Installed by bootstrap.sh as /usr/local/bin/runq (root-owned).
# Every command runs as apx against the host queue, so you never need to become apx yourself:
#   runq ls | runq show ID | runq budget            look
#   runq add BRIEF.yaml                             queue (or: open an issue labelled `runq` with a ```yaml brief block)
#   runq pause ID | resume ID | stop ID             one job
#   runq stop-all | start-all                       everything; a running job halts at its next step
#   runq off | on                                   disable or enable the timer itself
#   runq log                                        follow the last passes
#   runq audit                                      check the audit log's hash chain
set -eu
case "${1:-}" in
  off) exec sudo systemctl disable --now runq.timer ;;
  on) exec sudo systemctl enable --now runq.timer ;;
  log) exec sudo journalctl -u runq.service -n 200 -f ;;
  audit) exec sudo -u apx -H sh -c 'cd /srv/apx/current; PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/srv/apx/current/src /srv/apx/venv/bin/python -m autopilot.runq.audit verify /home/apx/.apx/runq/audit.jsonl' ;;
  add)
    [ -r "${2:-}" ] || { echo "usage: runq add BRIEF.yaml" >&2; exit 2; }
    tmp="$(sudo -u apx mktemp /home/apx/.apx/runq/brief.XXXXXX)"
    sudo -u apx tee "$tmp" >/dev/null <"$2"
    sudo -u apx -H sh -c 'set -a; . /home/apx/.apx/apx.env; set +a; cd /srv/apx/current; PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/srv/apx/current/src RUNQ_DB=/home/apx/.apx/runq/runq.sqlite RUNQ_CONFIG=/home/apx/.apx/runq.yaml /srv/apx/venv/bin/python -m autopilot.runq.cli add "$0"; rc=$?; rm -f "$0"; exit $rc' "$tmp"
    ;;
  *)
    exec sudo -u apx -H sh -c 'set -a; . /home/apx/.apx/apx.env; set +a; cd /srv/apx/current; PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/srv/apx/current/src RUNQ_DB=/home/apx/.apx/runq/runq.sqlite RUNQ_CONFIG=/home/apx/.apx/runq.yaml exec /srv/apx/venv/bin/python -m autopilot.runq.cli "$@"' sh "$@"
    ;;
esac
