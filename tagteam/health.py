"""Advisory reviewer health: recent call outcomes (history plus probes) demote a failing reviewer, never block it.

`problems()` is the one place tagteam's own health is judged; every surface renders what it returns."""
import collections
import math
import time

from . import state

WINDOW = 7 * 86400
TURN_TTL = 86400               # a turn problem goes with its run's text after a day
GLYPH = {"degraded": "▲", "broken": "■"}
# level: degraded | broken. scope: turn (one run) | maintenance (state files). who: the slots or agent affected
# ("" = the whole turn). what: why, in a few words. fix: what to do, or None.
Problem = collections.namedtuple("Problem", "level scope who what fix")
REASONS = {"no reviewers configured": "no reviewers configured → tagteam install",
           "interrupted": "stopped before reviewers finished"}


def calls(reviewer, n=4):
    """The last `n` call outcomes for `reviewer`, oldest first."""
    since = time.time() - WINDOW
    rows = [r for f in ("history.jsonl", "probes.jsonl") for r in state.read_jsonl(state.path(f), since)
            if r.get("reviewer") == reviewer]
    rows.sort(key=lambda r: r.get("ts", 0))
    return [bool(r.get("ok")) for r in rows[-n:]]


def last_real_call_ok(reviewer):
    """Whether `reviewer`'s latest real call (history.jsonl, not a probe) in the window succeeded."""
    rows = [r for r in state.read_jsonl(state.path("history.jsonl"), time.time() - WINDOW)
            if r.get("reviewer") == reviewer]
    return bool(rows) and bool(max(rows, key=lambda r: r.get("ts", 0)).get("ok"))


def is_demoted(reviewer):
    c = calls(reviewer)
    return len(c) >= 4 and c.count(False) >= 3 and not c[-1]


def note_probe(reviewer, ok, kind, detail=""):
    """kind: "probe" or "canary"."""
    state.append_jsonl(state.path("probes.jsonl"), {"ts": time.time(), "reviewer": reviewer, "ok": ok, "probe": True,
                                                     "kind": kind, "detail": detail})


def load():
    d = state.read_json(state.path("health.json"), {})
    return d if isinstance(d, dict) else {}


def save(d):
    with state.locked("health"):
        state.write_json(state.path("health.json"), d)


def update(fn):
    """Write fn(current dict) unless it returns None, all under the health lock; returns what fn returned.
    Lock order: heal / heal-run, then health; never take those while holding this one."""
    with state.locked("health"):
        d = fn(load())
        if d is not None:
            state.write_json(state.path("health.json"), d)
        return d


def event(reviewer, action, why):
    state.append_jsonl(state.path("heal.jsonl"),
                       {"ts": time.time(), "reviewer": reviewer, "action": action, "why": why})


def events(n=5):
    return state.read_jsonl(state.path("heal.jsonl"))[-n:]


def needs_you(d=None):
    """[(key, text)] for what only the user can fix; reviewers keyed by name, authors as "author:<name>"."""
    d = load() if d is None else d
    out = []
    for section, prefix in (("reviewers", ""), ("authors", "author:")):
        for name, e in (d.get(section) if isinstance(d.get(section), dict) else {}).items():
            if isinstance(e, dict) and e.get("status") == "needs_you":
                out.append((prefix + name, f"{name}: {e.get('reason') or 'needs you'}"))
    return out


def problems(run=None, maintenance=True, now=None):
    """[Problem] for `run`'s turn (none once it is a day old), then, with `maintenance`, the standing ones."""
    now = time.time() if now is None else now
    out = _turn(run) if run and now - run.get("ts", 0) <= TURN_TTL else []
    return out + (_maintenance(now) if maintenance else [])


def line(p):
    """One line for any surface: `▲ code/tests not reviewed: agy timed out (240s)`, `▲ agy: paused → ...`."""
    text = f"{p.who} {p.what}".strip() if p.scope == "turn" else f"{p.who}: {p.what}"
    return f"{GLYPH[p.level]} {text}" + (f" → {p.fix}" if p.fix else "")


def _turn(run):
    reason = run.get("reason")
    if reason == "reverted":
        return []
    if reason:
        what, _, fix = REASONS.get(reason, reason).partition(" → ")
        if run.get("stops_in_a_row"):
            what += f" ({run['stops_in_a_row']} in a row)"
            fix = "check `git config --list --show-origin` and .git/hooks"
        out = [Problem("broken", "turn", "", f"not reviewed: {what}", fix or None)]
    elif "assignments" in run:
        out = _coverage(run["assignments"])
    else:
        out = _legacy(run)
    out += [Problem("degraded", "turn", r, "disabled: wrote outside read-only", "tagteam doctor --clear")
            for r in run.get("disabled") or []]
    if run.get("real_repo_changed"):
        out.append(Problem("degraded", "turn", "", "your repo changed during review", "see tagteam.log"))
    return out


def _coverage(assignments):
    gaps = [a for a in assignments if a.get("outcome") != "ok" and not a.get("covered_by")]
    if not gaps:
        return []
    if len(gaps) == len(assignments):
        return [Problem("broken", "turn", "", f"not reviewed: {_why(gaps)}", None)]
    kinds = {}
    for a in assignments:
        kinds.setdefault(a["kind"], []).append(a in gaps)
    who = ", ".join(k if all(missing) else ", ".join(f"{a['kind']}/{a['lens']}" for a in gaps if a["kind"] == k)
                    for k, missing in kinds.items() if any(missing))
    return [Problem("degraded", "turn", who, f"not reviewed: {_why(gaps)}", None)]


def _why(gaps):
    """`opencode, agy timed out (240s) · no eligible reviewer`: each failure once, reviewers grouped by outcome."""
    words = {"timeout": "timed out", "auth": "not logged in", "error": "failed"}
    by, secs, other = {}, {}, []
    for a in gaps:
        o, r = a.get("outcome"), a.get("reviewer")
        if o in words and r:
            by.setdefault(o, [])
            if r not in by[o]:
                by[o].append(r)
            if o == "timeout" and isinstance(a.get("seconds"), (int, float)):
                secs[o] = max(secs.get(o, 0), a["seconds"])
        elif (text := a.get("reason") or "not run") not in other:
            other.append(text)
    parts = [f"{', '.join(rs)} {words[o]}" + (f" ({secs[o]:.0f}s)" if o in secs else "") for o, rs in by.items()]
    return " · ".join(parts + other)


def _legacy(run):
    """A run from before assignments were recorded: only which reviewers failed is known."""
    revs, failed = run.get("reviewers") or [], run.get("failed") or []
    finished = {bad for new, bad in (run.get("fallback_for") or {}).items() if new not in failed}
    bad = [r for r in failed if r not in finished]
    if not revs:
        return [] if run.get("action") == "block" or run.get("confirm") else [
            Problem("broken", "turn", "", "not reviewed: no reviewer was available", None)]
    if set(failed) >= set(revs):
        return [Problem("broken", "turn", "", f"not reviewed: {', '.join(bad)} failed", None)]
    return [Problem("degraded", "turn", "", f"partly reviewed: {', '.join(bad)} failed", None)] if bad else []


def _maintenance(now):
    """Standing problems from health.json, disabled.json, cooldowns, hook trust, hook errors and the config."""
    from . import config, doctor, harnesses, limits, quota
    out, named = [], set()

    def add(who, what, fix=None):
        if who not in named:
            named.add(who)
            out.append(Problem("degraded", "maintenance", who, what, fix))
    try:
        use = config.load()["reviewers"].get("use") or []
    except config.ConfigError:
        use = []
        add("config", "config error", "tagteam config")
    d = load()
    for section in ("reviewers", "authors"):
        for name, e in (d.get(section) if isinstance(d.get(section), dict) else {}).items():
            if isinstance(e, dict) and e.get("status") in ("needs_you", "demoted"):
                what, _, fix = (e.get("reason") or e["status"]).partition(" → ")
                add(name, what if e["status"] == "needs_you" else f"demoted: {what}", fix or None)
    off, cooling = limits.disabled(), quota.cooldowns()
    if off is None or cooling is None:
        add("reviewers", "safety state unreadable, so none review", "tagteam doctor --clear")
    for name in use:
        if off and name in off:
            add(name, "disabled: wrote outside read-only", "tagteam doctor --clear")
        elif cooling and cooling.get(name, 0) > now:
            add(name, f"paused {math.ceil((cooling[name] - now) / 60)} more min after failures",
                "tagteam doctor --clear")
    for name, h in harnesses.ALL.items():
        if h.hook_trust and doctor.hook_entries(h.hooks_path()):
            trust = h.hook_trust()
            if trust in ("unapproved", "stale"):
                add(name, "hooks not approved, so its turns aren't reviewed" if trust == "unapproved" else
                    "hooks changed since you approved them, so its turns aren't reviewed", f"approve them in {name} (/hooks)")
    errors = [t for t in (state.read_json(state.path("status.json")) or {}).get("errors", []) if t >= now - TURN_TTL]
    if errors:
        add("hooks", f"{len(errors)} hook error{'s' if len(errors) != 1 else ''} in 24h", "see tagteam.log")
    return out


def notice(now=None):
    """" · ▲ text; text" for needs-you items not shown in the last day (stamped as shown), else ""."""
    now = time.time() if now is None else now
    fresh = []

    def stamp(d):
        seen = d.get("noticed") if isinstance(d.get("noticed"), dict) else {}
        fresh.extend((k, t) for k, t in needs_you(d) if now - seen.get(k, 0) >= 86400 or seen.get(k, 0) > now)
        return {**d, "noticed": {**seen, **{k: now for k, _ in fresh}}} if fresh else None
    update(stamp)
    return " · ▲ " + "; ".join(t for _, t in fresh) if fresh else ""
