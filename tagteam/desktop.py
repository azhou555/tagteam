"""Desktop notifications: the one channel that reaches a user whose agent can't show tagteam's notices
(Copilot, agy, OpenCode 2.x), and anyone whose hook failed before it could say so."""
import json
import os
import shutil
import subprocess
import sys
import time

from . import state

QUIET_S = 3600                  # at most one per agent session per hour


def _send(title, text):
    """Pop one notification; quietly nothing where there is no notifier."""
    if os.environ.get("TAGTEAM_NO_DESKTOP"):
        return
    if sys.platform == "darwin" and shutil.which("osascript"):
        script = f"display notification {json.dumps(text)} with title {json.dumps(title)}"
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    elif shutil.which("notify-send"):
        subprocess.run(["notify-send", title, text], capture_output=True, timeout=10)


SEND = _send                    # tests replace it: no test may pop a real notification


def alert(agent, session_id, text, now=None):
    """Show `text` unless this agent session had one in the last hour; True if shown. Never raises."""
    now = time.time() if now is None else now
    key = f"{agent}:{session_id}"
    try:
        with state.locked("alerts"):
            p = state.path("alerts.json")
            seen = {k: t for k, t in (state.read_json(p) or {}).items()
                    if isinstance(t, (int, float)) and now - QUIET_S < t <= now}
            if key in seen:
                return False
            state.write_json(p, {**seen, key: now})
        SEND("tagteam", text)
        return True
    except Exception as e:
        state.log("desktop notification failed", error=repr(e))
        return False
