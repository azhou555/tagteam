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
    """Pop one notification; True if a notifier took it, False where there is none."""
    if os.environ.get("TAGTEAM_NO_DESKTOP"):
        return False
    if sys.platform == "darwin" and shutil.which("osascript"):
        argv = ["osascript", "-e", f"display notification {json.dumps(text)} with title {json.dumps(title)}"]
    elif shutil.which("notify-send"):
        argv = ["notify-send", title, text]
    else:
        return False
    return subprocess.run(argv, capture_output=True, timeout=10).returncode == 0


SEND = _send                    # tests replace it: no test may pop a real notification


def alert(agent, session_id, text, now=None):
    """Show `text` unless this agent session was shown one in the last hour; True if shown. Only a shown one
    uses up the hour. Never raises."""
    now = time.time() if now is None else now
    key = f"{agent}:{session_id}"
    try:
        with state.locked("alerts"):
            p = state.path("alerts.json")
            seen = {k: t for k, t in (state.read_json(p) or {}).items()
                    if isinstance(t, (int, float)) and now - QUIET_S < t <= now}
            if key in seen or not SEND("tagteam", text):
                return False
            state.write_json(p, {**seen, key: now})
        return True
    except Exception as e:
        state.log("desktop notification failed", error=repr(e))
        return False
