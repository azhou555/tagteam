"""Hard loop stops: hourly reservation, per-session digest memory, per-session lock, failure breaker."""
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import time

from . import quota, state

HOUR = 3600
STATE_ERROR = "state error, see tagteam.log"
MAX_DIGESTS = 50
BREAKER_FAILURES = 2
TRIP_WINDOW = 7 * 86400


def safe_session_key(agent, session_id):
    """`<agent>-<session id>` made safe for a file name: names the session's state file and lock."""
    return f"{agent}-" + "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id or "nosession")


def limit_reason(cfg):
    return f"review limit reached ({cfg['limits']['max_reviews_per_hour']} per hour)"


def reserve(run_id, session_key, now, cfg):
    """Take one of the hour's review slots before any reviewer starts. None if taken, else why not to review."""
    try:
        with state.locked("limits"):
            p = state.path("reservations.jsonl")
            live = state.read_jsonl(p, now - HOUR)
            if len(live) >= cfg["limits"]["max_reviews_per_hour"]:
                state.log("hourly review limit reached", run_id=run_id, session=session_key, count=len(live))
                return limit_reason(cfg)
            live.append({"run_id": run_id, "session": session_key, "ts": now})
            tmp = p.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text("".join(json.dumps(r) + "\n" for r in live))
            os.replace(tmp, p)
            return None
    except OSError as e:
        state.log("reservation state unusable, not reviewing", run_id=run_id, error=repr(e))
        return STATE_ERROR


def digest(artifacts, extra=""):
    """Hash of the diffs reviewed; `extra` (an author's rebuttal) makes a re-review of the same diff its own entry."""
    h = hashlib.sha256()
    if extra:
        h.update(f"{len(extra)}:{extra}".encode())      # length-prefixed so it can't run into the diff parts
    for part in sorted(a["path"] + "\0" + a["diff"] for a in artifacts):
        h.update(part.encode() + b"\1")
    return h.hexdigest()


def _session_path(session_key):
    return state.path("sessions", f"{session_key}.json")


def remembered(session_key, dig):
    """The verdict {action, blocking, message} a finished run recorded for this digest this turn, if any."""
    return (state.read_json(_session_path(session_key), {}).get("digests") or {}).get(dig)


def remember(session_key, dig, action, blocking, message=None, turn_id=None):
    """Best effort: a finished verdict is never lost to a state error. Memory is per turn, so nothing is
    written once a new turn (another `turn_id`) owns the session file."""
    try:
        with state.locked(session_key):
            p = _session_path(session_key)
            s = state.read_json(p)
            if not s or s.get("turn_id") != turn_id:
                return
            d = s.setdefault("digests", {})
            d.pop(dig, None)
            d[dig] = {"action": action, "blocking": blocking, "message": message}
            while len(d) > MAX_DIGESTS:
                del d[next(iter(d))]
            state.write_json(p, s)
    except OSError as e:
        state.log("digest not remembered", session=session_key, error=repr(e))


def note_result(reviewer, ok, cfg):
    """Two failures in a row pause the reviewer for cooldown_min; any success clears the count. Best effort."""
    try:
        with state.locked("failures"):
            p = state.path("failures.json")
            counts = state.read_dict(p) or {}
            had = counts.get(reviewer, 0)
            before = had if isinstance(had, int) else 0      # malformed: start over
            tripped = not ok and before + 1 >= BREAKER_FAILURES
            n = 0 if ok or tripped else before + 1
            if n != had:
                counts[reviewer] = n
                state.write_json(p, counts)
        if tripped:
            state.log("reviewer failed twice in a row; paused", reviewer=reviewer,
                      minutes=cfg["limits"]["cooldown_min"])
            quota.cooldown(reviewer, cfg["limits"]["cooldown_min"])
    except Exception as e:                           # the review matters more than its count
        state.log("failure count not updated", reviewer=reviewer, error=repr(e))


HELD, BUSY, ERROR = "held", "busy", "error"


@contextlib.contextmanager
def session_lock(author, session_id, wait=0):
    """Yields (HELD, fd), or (BUSY, None) if another review still has this session after `wait` seconds, or
    (ERROR, None) if the lock itself failed. The kernel frees the lock once every process holding `fd` is gone,
    so a child given `fd` keeps it; never LOCK_UN, which would free it for that child too."""
    try:
        f = open(state.path("locks", f"session-{safe_session_key(author, session_id)}.lock"), "w")
    except OSError as e:
        state.log("session lock unavailable", error=repr(e))
        yield ERROR, None
        return
    with f:
        until = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                    state.log("session lock failed", error=repr(e))
                    yield ERROR, None
                    return
                if time.monotonic() >= until:
                    yield BUSY, None
                    return
                time.sleep(0.2)
        yield HELD, f.fileno()


def disabled():
    """{reviewer: {reason, ts}} for reviewers that wrote to the real tree, until `clear_disabled`.
    None if the list exists but can't be read: every reviewer counts as disabled until `doctor --clear`."""
    return state.read_dict(state.path("disabled.json"))


def trips():
    """{reviewer: {trips: [{ts, run_id}], latched}}: the write-trip history `reenable` never erases.
    None if unreadable: no one is re-enabled until `doctor --clear`."""
    return state.read_dict(state.path("trips.json"))


def _history(t, d, reviewer):
    """(trip list, latched) for `reviewer`. A `disabled.json` entry newer than the last recorded trip (no record at
    all, or a trip lost to a failed write) counts as one more trip, latched if within TRIP_WINDOW of the one before.
    `disable` stamps both files with the same time, so a recorded trip is never counted twice. An entry's own
    `latched` flag (a canary write) latches too, so a failed trips write can't drop it.
    None if the record is malformed (fail closed)."""
    h = t.get(reviewer)
    if h is not None and (not isinstance(h, dict) or not isinstance(h.get("trips"), list)
                          or not all(isinstance(x, dict) for x in h["trips"])):
        return None
    past, latched = (h["trips"], bool(h.get("latched"))) if h else ([], False)
    e = d.get(reviewer)
    if isinstance(e, dict):
        latched = latched or e.get("latched") is True
        stamps = [x.get("ts") for x in past if isinstance(x.get("ts"), (int, float))]
        ts = e.get("ts")
        if not past or isinstance(ts, (int, float)) and (not stamps or ts > max(stamps)):
            near = isinstance(ts, (int, float)) and any(ts - x <= TRIP_WINDOW for x in stamps)
            past, latched = past + [{"ts": ts, "run_id": None}], latched or near
    return past, latched


def disable(reviewer, reason, run_id=None, latch=False, repo=None):
    """Also records a trip, with the repo it happened in (the canary re-tests there); latches on `latch` (a canary
    write) or a trip within 7 days of the last.
    Best effort: a failed write is logged, never raised. An unreadable trips file is left alone."""
    try:
        with state.locked("disabled"):
            d = disabled()
            if d is None:                            # rewriting it would re-enable everyone else
                state.log("disabled list unreadable; left as is", reviewer=reviewer, reason=reason)
                return
            now = time.time()
            with state.locked("trips"):
                t = trips()
                h = None if t is None else _history(t, d, reviewer)
                was = d.get(reviewer)
                keep = latch or isinstance(was, dict) and was.get("latched") is True     # survives a lost trips write
                where = {"repo": repo} if repo else {}
                d[reviewer] = {"reason": reason, "ts": now, **where, **({"latched": True} if keep else {})}
                state.write_json(state.path("disabled.json"), d)
                if h is None:
                    state.log("trips unreadable; history left as is", reviewer=reviewer, run_id=run_id)
                    return
                past, latched = h
                recent = any(isinstance(x.get("ts"), (int, float)) and now - x["ts"] <= TRIP_WINDOW for x in past)
                t[reviewer] = {"trips": past + [{"ts": now, "run_id": run_id, **where}],
                               "latched": latched or latch or recent}
                state.write_json(state.path("trips.json"), t)
    except OSError as e:
        state.log("reviewer not disabled", reviewer=reviewer, error=repr(e))


def set_repo(reviewer, repo):
    """Record the repo of a disabled entry that has none (a migrated one, found through its run's request.json) before
    that run dir is pruned. Leaves ts and latched alone; best effort."""
    try:
        with state.locked("disabled"):
            d = disabled()
            e = (d or {}).get(reviewer)
            if isinstance(e, dict) and not e.get("repo"):
                d[reviewer] = {**e, "repo": repo}
                state.write_json(state.path("disabled.json"), d)
    except OSError as e:
        state.log("trip repo not recorded", reviewer=reviewer, error=repr(e))


def canary_eligible():
    """Disabled, unlatched reviewers, however old the trip. [] if either file is unreadable."""
    d, t = disabled(), trips()
    if d is None or t is None:
        return []
    return [r for r in d if (h := _history(t, d, r)) is not None and not h[1]]


def trip_count(reviewer):
    """Trips recorded for `reviewer` (1 for a migrated entry); None if either file is unreadable or malformed."""
    d, t = disabled(), trips()
    h = None if d is None or t is None else _history(t, d, reviewer)
    return None if h is None else len(h[0])


def reenable(reviewer, expect_trips):
    """Drop `reviewer` from the disabled list if it isn't latched and no trip landed since `expect_trips`.
    First saves the reconciled history, so a trip known only from the disabled entry (a migrated or lost one) still
    counts toward the next latch; if that write fails it stays disabled. False, changing nothing, otherwise."""
    try:
        with state.locked("disabled"), state.locked("trips"):
            d, t = disabled(), trips()
            h = None if d is None or t is None else _history(t, d, reviewer)
            if h is None or reviewer not in d or h[1] or len(h[0]) != expect_trips:
                return False
            t[reviewer] = {**(t.get(reviewer) or {}), "trips": h[0], "latched": False}
            state.write_json(state.path("trips.json"), t)
            del d[reviewer]
            state.write_json(state.path("disabled.json"), d)
            return True
    except OSError as e:
        state.log("reviewer not re-enabled", reviewer=reviewer, error=repr(e))
        return False


def clear_disabled():
    try:
        with state.locked("disabled"), state.locked("trips"):
            state.write_json(state.path("disabled.json"), {})
            state.write_json(state.path("trips.json"), {})
    except OSError as e:
        state.log("disabled reviewers not cleared", error=repr(e))


def clear_pauses():
    """Forget cooldowns and failure counts (`doctor --clear`). False if the state couldn't be written."""
    try:
        for name in ("cooldowns", "failures"):
            with state.locked(name):
                state.write_json(state.path(f"{name}.json"), {})
        return True
    except OSError as e:
        state.log("paused reviewers not cleared", error=repr(e))
        return False
