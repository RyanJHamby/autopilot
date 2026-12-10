"""Phone notifications for runq: one HTTPS POST per event to an ntfy topic URL (ntfy.sh or a self-hosted server).

The URL lives in a 0600 file owned by apx (RUNQ_NOTIFY_FILE, default ~/.apx/runq-notify-url). On ntfy.sh the topic name is the only
secret, so make it long and random. An optional second line is an access token, sent as a Bearer header. No file means no
notifications. A failure to notify is logged and never stops the queue. Text passes through apx's redactor first."""
from __future__ import annotations

import os
import sys
import urllib.request
from pathlib import Path

from autopilot.apx.redact import redact

PRIORITY = {"done": "default", "pr": "default", "blocked": "high", "failed": "high", "needs_human": "high", "budget": "low"}


def target(path: str | None = None) -> tuple[str, str] | None:
    p = Path(os.path.expanduser(path or os.environ.get("RUNQ_NOTIFY_FILE", "~/.apx/runq-notify-url")))
    if not p.is_file():
        return None
    lines = [ln.strip() for ln in p.read_text().splitlines() if ln.strip()]
    if not lines or not lines[0].startswith("https://"):
        return None
    return lines[0], (lines[1] if len(lines) > 1 else "")


def send(kind: str, title: str, body: str, *, click: str = "", path: str | None = None, opener=urllib.request.urlopen) -> bool:
    t = target(path)
    if t is None:
        return False
    url, token = t
    headers = {"Title": redact(title)[:200].encode("ascii", "replace").decode(), "Priority": PRIORITY.get(kind, "default"),
               "Tags": f"runq,{kind}"}
    if click.startswith("https://"):
        headers["Click"] = click
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=redact(body)[:3000].encode(), method="POST", headers=headers)
    try:
        with opener(req, timeout=10):
            return True
    except Exception as e:  # noqa: BLE001 - notification is best effort
        print(f"runq notify failed: {type(e).__name__}", file=sys.stderr)
        return False
