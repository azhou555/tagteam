"""Live review state for the Claude status line, `tagteam watch`, `tagteam status` and the SwiftBar menu.
Imports only `state` up front (config only when a run is recorded) so a 2s tick stays cheap.

active/<run_id>.json   one per running review; its owner holds active/<run_id>.lock for its whole life
runs.jsonl             one line per finished review (a "review" = a run, not a reviewer call)
status.json            rollup the status line reads: last result per session, recent hook errors
"""
import contextlib
import fcntl
import json
import os
import sys
import textwrap
import time

from . import health, state
from .verdict import loc as _loc

ERROR_WINDOW = 86400
SESSION_TTL = 7 * 86400


def _active_dir():
    return state.path("active", "x").parent


@contextlib.contextmanager
def tracking(rec):
    """Publish `rec` as a running review until the block exits; yields update(reviewer, meta), which also takes a
    reviewer not in `rec` (a fallback)."""
    d = _active_dir()
    lock_path, json_path = d / f"{rec['run_id']}.lock", d / f"{rec['run_id']}.json"
    rec = {**rec, "pid": os.getpid(), "reviewers": {r: {"state": "running"} for r in rec["reviewers"]}}
    with open(lock_path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state.write_json(json_path, rec)

        def update(reviewer, meta):
            rec["reviewers"][reviewer] = ({"state": "running"} if meta is None else        # None: a fallback starts
                                          {"state": "done" if meta.get("ok") else "failed",
                                           "secs": meta.get("duration")})
            state.write_json(json_path, rec)
        try:
            yield update
        finally:
            for p in (json_path, lock_path):
                with contextlib.suppress(OSError):
                    p.unlink()


def _alive(lock_path):
    try:
        with open(lock_path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


def active(now=None):
    """Running reviews, oldest first. A record whose owner died is recorded as an interrupted run by the one
    reader that claims it; one that passed `expires` is dropped."""
    now = now or time.time()
    out = []
    for p in sorted(_active_dir().glob("*.json")):
        rec = state.read_json(p)
        lock_path = p.with_suffix(".lock")
        alive = _alive(lock_path)
        if rec and now <= rec.get("expires", 0) and alive:
            out.append(rec)
            continue
        try:
            p.unlink()
        except FileNotFoundError:
            continue                                 # another reader claimed it, or the owner just finished
        except OSError:
            pass
        else:
            if rec and not alive:
                run = {**{k: rec[k] for k in ("run_id", "author", "session_id", "tag", "round", "max_rounds")},
                       "ts": rec["started"], "prior": rec.get("prior", 0), "mode": rec.get("mode", "block"),
                       "reviewers": list(rec["reviewers"]), "action": "allow", "blocking": 0, "suggestions": 0, "advisory": 0,
                       "failed": [], "duration": round(now - rec["started"], 1), "reason": "interrupted"}
                _roll(run)
                _on_review(run)
        if not alive:                                # a live owner still holds it, and may rewrite its record
            with contextlib.suppress(OSError):
                lock_path.unlink()
    return out


def _day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _load_status(now):
    s = state.read_json(state.path("status.json")) or {}
    s.setdefault("sessions", {})
    s["errors"] = [t for t in s.get("errors", []) if t >= now - ERROR_WINDOW]
    return s


def record_run(run, now=None):
    """Append a finished run, roll it into status.json, and hand it to the user's `hooks.on_review` command.
    A review killed earlier is recorded first, so it never lands after, and shows over, a later run."""
    active()
    _roll(run, now)
    _on_review(run)


def _on_review(run):
    """Start `hooks.on_review` detached with the run as JSON on stdin. Never waits on it, never raises."""
    import subprocess
    from . import config
    try:
        cmd = config.load()["hooks"]["on_review"]
        if not cmd:
            return
        kind = outcome(run)[0]
        problems = ";".join(f"{p.level}:{p.who}:{p.what}".replace(";", ",")
                            for p in health.problems(run, maintenance=False))
        env = {**os.environ, "TAGTEAM_OUTCOME": kind, "TAGTEAM_SUMMARY": summary(run), "TAGTEAM_PROBLEMS": problems,
               "TAGTEAM_MODE": run.get("mode", "block"), "TAGTEAM_AUTHOR": run.get("author", ""),
               "TAGTEAM_DEPTH": "1"}
        p = subprocess.Popen(["sh", "-c", cmd], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, env=env)
        with contextlib.suppress(BrokenPipeError), p.stdin:     # a command may exit without reading it
            p.stdin.write(json.dumps({**run, "outcome": kind, "summary": summary(run)}).encode())
    except Exception as e:                           # a notification must never cost the hook its verdict
        state.log("on_review command failed", error=repr(e))


def _roll(run, now=None):
    """Append and roll up, atomically with respect to other writers. `now` is when the run finished; backfill
    passes the run's own start time."""
    now = now or time.time()
    with state.locked("runs"):
        state.append_jsonl(state.path("runs.jsonl"), run)
        s = _load_status(now)
        s["sessions"] = {k: v for k, v in s["sessions"].items() if v["ts"] >= now - SESSION_TTL}
        s["sessions"][f"{run['author']}:{run['session_id']}"] = {
            k: run[k] for k in ("ts", "action", "blocking", "advisory", "reviewers", "failed", "round")}
        s["sessions"][f"{run['author']}:{run['session_id']}"].update(
            {k: run[k] for k in ("prior", "confirm", "reason", "max_rounds", "mode", "suggestions", "assignments",
                                 "fallback_for", "disabled", "real_repo_changed", "stops_in_a_row") if k in run})
        state.write_json(state.path("status.json"), s)


def backfill():
    """Seed runs.jsonl from finished run dirs once, so counts include reviews from before it existed."""
    if state.path("runs.jsonl").exists():
        return 0
    calls = {}
    for h in state.read_jsonl(state.path("history.jsonl")):
        calls.setdefault(h["run_id"], []).append(h.get("duration", 0))
    runs = []
    for v in sorted(state.path("runs", "x").parent.glob("*/verdict.json")):
        req, d = state.read_json(v.parent / "request.json", {}), state.read_json(v, {})
        try:
            ts = time.mktime(time.strptime(v.parent.name.split("-")[0], "%Y%m%dT%H%M%S"))
        except ValueError:
            continue
        runs.append({"ts": ts, "run_id": v.parent.name, "author": req.get("author", "?"),
                     "session_id": req.get("session_id", ""), "tag": req.get("tag", "turn"),
                     "round": req.get("round", 1), "reviewers": list(req.get("assignments", {})),
                     "action": d.get("action", "allow"), "blocking": len(d.get("blocking", [])),
                     "advisory": len(d.get("advisory", [])), "failed": d.get("failed", []),
                     "duration": max(calls.get(v.parent.name, [0]))})
    for run in runs:
        _roll(run, now=run["ts"])                    # history: no on_review
    return len(runs)


def note_error(now=None):
    now = now or time.time()
    with state.locked("runs"):
        s = _load_status(now)
        s["errors"].append(now)
        state.write_json(state.path("status.json"), s)


# Pastel palette. ansi: 256-color code for terminals. hex: SwiftBar "light-mode,dark-mode" (deeper shade on a
# light menu bar, where pastels wash out).
BRAND = {"ansi": 108, "hex": "#5E8C61,#A3C9A8", "sf": "person.2.fill"}            # sage
AGENTS = {"claude": {"ansi": 215, "hex": "#C8692E,#FFB87A"},                         # orange
          "codex": {"ansi": 151, "hex": "#3E9670,#AEE6C4"},                          # mint
          "copilot": {"ansi": 183, "hex": "#8A5CC2,#D9B8FF"},                        # lavender
          "agy": {"ansi": 111, "hex": "#3F72C4,#8FB8FF"},                            # blue
          "opencode": {"ansi": 186, "hex": "#8C8A2E,#E6E39A"}}                       # khaki
DOT = ":circle.fill:"                                # SwiftBar colors a whole line's text, so an agent gets a dot
# Two axes, glyphs never shared. Your code: the review's outcome.
CODE = {
    "running": {"icon": "⟳", "label": "Reviewing", "ansi": 223, "sf": "arrow.triangle.2.circlepath",
                "hex": "#C27C2C,#FFD8A8"},
    "passed": {"icon": "✓", "label": "Review passed", "ansi": 158, "sf": "checkmark.seal.fill",
               "hex": "#3A9E6F,#B5EAD7"},
    "resolved": {"icon": "✓", "label": "Issues resolved", "ansi": 158, "sf": "checkmark.seal.fill",
                 "hex": "#3A9E6F,#B5EAD7"},
    "suggestions": {"icon": "●", "label": "Suggestions", "ansi": 153, "sf": "lightbulb.fill",
                    "hex": "#3B7DC4,#B3D4FF"},
    "blocked": {"icon": "✗", "label": "Changes requested", "ansi": 217, "sf": "xmark.octagon.fill",
                "hex": "#C8554F,#FFB3B3"},
    "unresolved": {"icon": "✗", "label": "Unresolved", "ansi": 217, "sf": "xmark.octagon.fill",
                   "hex": "#C8554F,#FFB3B3"},
}
# tagteam itself: a Problem's level (health.GLYPH).
TAGTEAM = {
    "degraded": {"icon": health.GLYPH["degraded"], "ansi": 221, "sf": "exclamationmark.triangle.fill",
                 "hex": "#B07A12,#FFD27A"},
    "broken": {"icon": health.GLYPH["broken"], "ansi": 210, "sf": "xmark.square.fill", "hex": "#B8433C,#FF9E9E"},
}
# A run nobody reviewed has no code outcome: it shows as broken, under its own label.
KINDS = {**CODE, **{k: {**TAGTEAM["broken"], "label": label} for k, label in (
    ("unreviewed", "Not reviewed"), ("failed", "Review failed"), ("interrupted", "Review interrupted"))}}


REASONS = {"no reviewers configured": "no reviewers configured; run tagteam install"}


def reviewer_label(run, name):
    """`copilot (for agy)` for a fallback, else the name."""
    bad = run.get("fallback_for", {}).get(name)
    return f"{name} (for {bad})" if bad else name


def outcome(run):
    """(kind, detail) for a finished run, in plain words. `prior` is how many issues were open going in."""
    prior, m = run.get("prior") or 0, run.get("max_rounds")
    reason = run.get("reason")
    if reason == "reverted":
        return "resolved", "changes reverted"
    owed = f" · {_plural(prior, 'earlier issue')} not re-checked" if prior else ""
    if reason == "interrupted":
        return "interrupted", "stopped before reviewers finished" + owed
    if reason:
        return "unreviewed", REASONS.get(reason, reason) + owed
    n = run["blocking"]
    if run.get("confirm") and n:                     # may be a re-issued block with no reviewer spawned
        return "unresolved", f"{_plural(n, 'issue')} still open after {_plural(m, 'fix round')}"
    if not run["reviewers"] and run["action"] != "block":      # a re-issued block spawned no one, but it is a verdict
        return "unreviewed", "no reviewer had quota available" + owed
    if run["reviewers"] and set(run["failed"]) >= set(run["reviewers"]):
        return "failed", "every reviewer errored or timed out" + owed
    where = f" (round {run['round']}/{m})" if m else ""
    if run["action"] == "block":
        return "blocked", (f"{_plural(n, 'issue')} to fix{where}" if not prior else
                           f"{_plural(n, 'issue')} still open after fixes{where}")
    notes = f", {_plural(run['advisory'], 'minor note')}" if run["advisory"] else ""
    if run.get("suggestions"):
        return "suggestions", f"{_plural(run['suggestions'], 'issue')}, not blocking{notes}"
    if prior:
        return "resolved", f"all {prior} fixed and re-checked{notes}"
    if run["advisory"]:
        return "passed", f"no blocking issues{notes}"
    return "passed", "no issues found"


def summary(run):
    """Plain one-line outcome for logs, `status` and run history."""
    kind, detail = outcome(run)
    return f"{KINDS[kind]['icon']} {KINDS[kind]['label']}: {detail}"


def result(run):
    """The code axis in a few words (`✓ passed`, `● 2 suggestions`), or None when nobody reviewed it."""
    kind, n = outcome(run)[0], run.get("blocking", 0)
    words = {"passed": "passed", "resolved": "resolved", "blocked": f"{n} to fix", "unresolved": f"{n} still open",
             "suggestions": _plural(run.get("suggestions", 0), "suggestion")}
    return f"{CODE[kind]['icon']} {words[kind]}" if kind in words else None


def _dur(secs):
    secs = int(secs or 0)
    return f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"


class Paint:
    """ANSI helpers that collapse to plain text when color is off."""

    def __init__(self, on):
        self.on = on

    def fg(self, code, text):
        return f"\x1b[38;5;{code}m{text}\x1b[0m" if self.on else text

    def dim(self, text):
        return f"\x1b[2m{text}\x1b[0m" if self.on else text

    def bold(self, text):
        return f"\x1b[1m{text}\x1b[0m" if self.on else text

    def agent(self, name, text=None):
        """An agent's name (or `text`, e.g. the name padded) in that agent's color."""
        return self.fg(AGENTS.get(name, BRAND)["ansi"], name if text is None else text)

    def agents(self, names, width=0, label=str):
        """Comma-joined agent names (as `label` words them), each in its color, padded to `width` as if
        uncolored; "-" for none."""
        plain = ",".join(map(label, names)) or "-"
        return (",".join(self.agent(n, label(n)) for n in names) or "-") + " " * (width - len(plain))

    def kind(self, kind, text):
        return self.fg(KINDS[kind]["ansi"], text)

    def brand(self, text):
        return self.fg(BRAND["ansi"], text)


def _progress(rec, now, paint=Paint(False)):
    parts = []
    for r, st in rec["reviewers"].items():
        if st["state"] == "running":
            parts.append(f"{paint.agent(r)} {paint.kind('running', '…')} {_dur(now - rec['started'])}")
        else:
            ok = st["state"] == "done"
            parts.append(f"{paint.agent(r)} {paint.kind('passed' if ok else 'blocked', '✓' if ok else '✗')} "
                         f"{_dur(st.get('secs'))}")
    return " · ".join(parts)


def _plural(n, word):
    return f"{n} {word}{'s' if n != 1 else ''}"


def _doing(r):
    """What a running review is, in words: `⟳ Reviewing in background` when the author isn't waiting."""
    if r.get("background"):
        return "⟳ Reviewing in background"
    return f"⟳ Reviewing {'plan' if r['tag'] == 'plan-gate' else 'changes'}, round {r['round']}/{r['max_rounds']}"


def _mode(run):
    return "blocking" if run.get("mode", "block") == "block" else "not blocking"


def sessions(now=None):
    """{session key: (label, session state)} for sessions active in the last week, oldest file first."""
    now = now or time.time()
    out = {}
    for p in sorted(state.path("sessions", "x").parent.glob("*.json")):
        try:
            fresh = p.stat().st_mtime >= now - SESSION_TTL
        except OSError:
            continue
        s = state.read_json(p) if fresh else None
        if isinstance(s, dict):
            author, _, sid = p.stem.partition("-")
            out[p.stem] = (f"{author} {sid[:8]}", s)
    return out


def open_issues(now=None):
    """[(session label, issue)] still open in sessions active in the last week."""
    return [(label, f) for label, s in sessions(now).values() for f in s.get("prior") or [] if isinstance(f, dict)]


def latest_runs(now=None):
    """{(author, session id): its latest run}, for sessions with a run in the last day."""
    now = now or time.time()
    return {(r.get("author"), r.get("session_id")): r for r in state.read_jsonl(state.path("runs.jsonl"), now - 86400)}


def problems(now=None):
    """[(session label or None, run or None, Problem)]: each recent session's turn problems, worst first, then
    the standing ones. One session's healthy review never hides another's unreviewed turn."""
    now = now or time.time()
    turn = [(f"{a} {(sid or '')[:8]}", r, p) for (a, sid), r in latest_runs(now).items()
            for p in health.problems(r, maintenance=False, now=now)]
    turn.sort(key=lambda x: x[2].level != "broken")
    return turn + [(None, None, p) for p in health.problems(now=now)]


def last_run(agent, session_id, now=None):
    """The session's latest run as status.json rolled it up, or None."""
    return _load_status(now or time.time())["sessions"].get(f"{agent}:{session_id}")


def short(p):
    """A turn problem in at most three words: `not reviewed`, `code/tests not reviewed`, `copilot disabled`."""
    if p.what.startswith("not reviewed"):
        return "not reviewed" if not p.who else f"{p.who} not reviewed" if "," not in p.who else "partly reviewed"
    return " ".join(f"{p.who} {p.what}".split(":")[0].split()[:3])


def segment(agent, session_id, now=None, color=False):
    """The tagteam line for one agent session's status bar: only what needs the user now. This session's turn
    problem and its open findings; `✓` otherwise. Counts, ages, names and maintenance live in the menu bar."""
    from . import limits
    now = now or time.time()
    paint = Paint(color)
    running = [r for r in active(now) if r["author"] == agent and r["session_id"] == session_id]
    last = last_run(agent, session_id, now)
    sess = state.read_json(state.path("sessions", f"{limits.safe_session_key(agent, session_id)}.json")) or {}
    prior = [f for f in sess.get("prior") or [] if isinstance(f, dict)]
    blocking = [f for f in prior if f.get("gate", "block") == "block"]
    parts = []
    if running:
        parts.append(paint.kind("running", CODE["running"]["icon"]))
    elif problems := sorted(health.problems(last, maintenance=False, now=now) if last else [],
                            key=lambda p: p.level != "broken"):
        parts.append(paint.fg(TAGTEAM[problems[0].level]["ansi"], f"{health.GLYPH[problems[0].level]} {short(problems[0])}"))
    if blocking or prior and last and outcome(last)[0] == "unresolved":   # the confirm round left them open
        parts.append(paint.kind("blocked", f"{CODE['blocked']['icon']} {len(blocking or prior)} open"))
    elif prior:
        parts.append(paint.kind("suggestions", f"{CODE['suggestions']['icon']} {len(prior)}"))
    return f"{paint.brand('tagteam')} " + (" │ ".join(parts) or paint.kind("passed", CODE["passed"]["icon"]))


def _today_and_week(now):
    week = state.read_jsonl(state.path("runs.jsonl"), now - 7 * 86400)
    return [r for r in week if r.get("reviewers") and _day(r["ts"] + r["duration"]) == _day(now)], week   # by finish day


def _num(d, key):
    v = d.get(key) if isinstance(d, dict) else None
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _usages(run):
    u = run.get("usage")
    return [x for x in u.values() if isinstance(x, dict)] if isinstance(u, dict) else []


def _week(now):
    """Last 7 days of runs in which a reviewer was actually asked; others spent nothing."""
    return [r for r in state.read_jsonl(state.path("runs.jsonl"), now - 7 * 86400) if r.get("reviewers")]


def week_spend(now=None, week=None):
    """(reviews, cost_usd, unreported) over the last 7 days. A review reported cost if any reviewer gave cost_usd."""
    week = _week(now or time.time()) if week is None else week
    costs = [[c for u in _usages(r) if (c := _num(u, "cost_usd")) is not None] for r in week]
    return len(week), sum(sum(c) for c in costs), sum(not c for c in costs)


def spend_line(reviews, cost, unreported, premium):
    line = f"This week: {_plural(reviews, 'review')} · "
    if unreported == reviews:
        line += "cost not reported"
    else:
        line += f"~${cost:.2f} reported" + (f" · {unreported} didn't report cost" if unreported else "")
    return line + (f" · {_plural(premium, 'premium request')}" if premium else "")


def week_lines(now=None, name=str):
    """The weekly spend line and, under it, reviews per reviewer."""
    week = _week(now or time.time())
    premium = sum(n for r in week for u in _usages(r) if (n := _num(u, "premium_requests")) is not None)
    return [spend_line(*week_spend(week=week), premium)] + (
        [f"by reviewer: {_counts(week, 'reviewers', name)}"] if any(r["reviewers"] for r in week) else [])


def _tally(runs, key):
    """[(name, count)], most first."""
    counts = {}
    for r in runs:
        for k in (r[key] if isinstance(r[key], list) else [r[key]]):
            counts[k] = counts.get(k, 0) + 1
    return sorted(counts.items(), key=lambda kv: -kv[1])


def _counts(runs, key, name=str):
    return "  ".join(f"{name(k)} {n}" for k, n in _tally(runs, key))


def _when(ts, now):
    return time.strftime("%H:%M" if _day(ts) == _day(now) else "%a %H:%M", time.localtime(ts))


def _heal_line(e, now):
    return f"{_when(e.get('ts', 0), now)} {e.get('reviewer') or 'tagteam'} {e.get('action')}: {e.get('why')}"


def _problem_text(label, p):
    return health.line(p) + (f"  ({label})" if label else "")


def render_watch(now=None, recent=5, color=False):
    """The live view, in the menu bar's order: problems, open issues, running reviews, history."""
    now = now or time.time()
    paint = Paint(color)
    lines = [f"tagteam watch  {time.strftime('%H:%M:%S', time.localtime(now))}"]
    found = problems(now)
    if found:
        lines.append("\nProblems:")
        lines += [f"  {paint.fg(TAGTEAM[p.level]['ansi'], _problem_text(label, p))}" for label, _, p in found]
    issues = open_issues(now)
    if issues:
        lines.append("\nOpen issues:")
        for gate, kind in (("block", "blocked"), ("advise", "suggestions")):
            lines += [f"  {paint.kind(kind, CODE[kind]['icon'])} [{f.get('severity')}] {_loc(f)}: {f.get('claim')}"
                      f"  ({label})" for label, f in issues if f.get("gate", "block") == gate]
    running = active(now)
    lines.append(f"\nRunning ({len(running)}):")
    lines += [f"  {paint.kind('running', _doing(r))}  {paint.agents([r['author']], 7)} {_progress(r, now, paint)}"
              for r in running] or ["  none"]
    today, week = _today_and_week(now)
    lines.append(f"\nReviews today: {len(today)}")
    for key, label in (("author", "by author"), ("reviewers", "by reviewer")):
        if today:
            lines.append(f"  {label:12} {_counts(today, key, paint.agent)}")
    lines.append("\n" + "\n".join(week_lines(now, paint.agent)))
    lines.append(f"\nLast {recent}:")
    for r in week[-recent:][::-1]:
        kind = outcome(r)[0]
        lines.append(f"  {_when(r['ts'], now):9}  {paint.agents([r['author']], 7)} -> "
                     f"{paint.agents(r['reviewers'], 14, lambda n: reviewer_label(r, n))} "
                     f"{paint.kind(kind, summary(r))}  ({_mode(r)}, {_dur(r['duration'])})")
    if not week:
        lines.append("  none")
    evs = health.events(5)
    if evs:
        lines.append("\nSelf-heal:")
        lines += [f"  {_heal_line(e, now)}" for e in evs]
    return "\n".join(lines)


def watch(once=False):
    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    while True:
        out = render_watch(color=color)
        if once:
            print(out)
            return
        sys.stdout.write("\x1b[H\x1b[2J" + out + "\n")
        sys.stdout.flush()
        time.sleep(1)


TEXT = "#1D1D1F,#F2F2F2"                             # a row with no click and no color is disabled, even one with a submenu


def _sb(text, **params):
    """One SwiftBar line; `|` in text would start the params, so swap it out."""
    text = text.replace("|", "¦")
    return text + (" | " + " ".join(f"{k}={v}" for k, v in params.items()) if params else "")


def _cut(text, width):
    """Free text on one line, at most `width` characters."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[:width - 1].rstrip() + "…"


def _row(depth, text, **params):
    """_sb for free text at a submenu depth; SwiftBar would read its own leading "-" as nesting or a separator."""
    return _sb("--" * depth + ("\u200b" if text.startswith("-") else "") + text, **params)


def _quote(text):
    """Free text as a SwiftBar parameter value."""
    return '"' + " ".join(str(text).split()).replace("\\", "/").replace('"', "'") + '"'


def _dot(name):
    return f"{DOT} {name}"


def _sb_icons(text, colors, **params):
    """_sb for a line with SF Symbols in it: each takes the next of `colors`, and the text keeps its own."""
    return _sb(text, **params, **{f"sfcolor{i}": c for i, c in enumerate(colors[:10], 1)})


def _agent_colors(names):
    return [AGENTS.get(n, BRAND)["hex"] for n in names]


def _header(kind, text):
    return _sb_icons(f":{CODE[kind]['sf']}: {text}", [CODE[kind]["hex"]], size=11, color="gray")


def _finding_rows(f, label, depth):
    """A finding's row and, one level down, the whole finding."""
    at, sub = _loc(f).rsplit("/", 1)[-1], depth + 1
    at = at if len(at) <= 24 else "…" + at[-23:]                       # the line number is at the end
    small = {"size": 11, "color": "gray"}
    facts = (f.get("severity"), ", ".join(f.get("reviewers") or []), label)
    rows = [_row(depth, _cut(f.get("claim"), 44), badge=_quote(at), color=TEXT), _row(sub, _loc(f), size=12, color=TEXT),
            _row(sub, " · ".join(x for x in facts if x), **small)]
    for name, text in (("", f.get("claim")), ("Evidence", f.get("evidence")), ("Fix", f.get("suggested_fix"))):
        parts = textwrap.wrap(str(text or ""), 72)
        if name and parts:
            rows.append(_row(sub, name, **small))
        rows += [_row(sub, x, size=12, color=TEXT) for x in parts]
    return rows


def _section(kind, title, found, cap=5):
    """A section's rows: up to `cap` findings, the rest under a submenu."""
    if not found:
        return []
    rows = [_header(kind, title)]
    for label, f in found[:cap]:
        rows += _finding_rows(f, label, 0)
    if found[cap:]:
        rows.append(_sb(f"{len(found) - cap} more…", color=TEXT))
        for label, f in found[cap:]:
            rows += _finding_rows(f, label, 1)
    return rows + ["---"]


def _minor_notes(now):
    """[(session label, note)] from each recent session's latest saved verdict: findings no agent sees."""
    out, latest = [], {}
    for r in state.read_jsonl(state.path("runs.jsonl"), now - SESSION_TTL):
        if state.path("runs", r["run_id"], "verdict.json").exists():
            latest[(r.get("author"), r.get("session_id"))] = r
    for (a, sid), r in latest.items():
        notes = (state.read_json(state.path("runs", r["run_id"], "verdict.json")) or {}).get("advisory") or []
        out += [(f"{a} {(sid or '')[:8]}", {**n, "gate": "note"}) for n in notes if isinstance(n, dict)]
    return out


def _fix_action(label, run, p):
    """A problem row's click: its fix. A tagteam command runs in a terminal; a log or run opens."""
    if run is not None:
        return {"bash": "/usr/bin/open", "param1": f'"{state.path("runs", run["run_id"], "x").parent}"',
                "terminal": "false"}
    if p.fix and p.fix.startswith("tagteam "):
        from . import install
        exe, *args = install.entry_argv()
        return {"bash": f'"{exe}"', **{f"param{i}": f'"{a}"' for i, a in enumerate([*args, *p.fix.split()[1:]], 1)},
                "terminal": "true"}
    if p.fix and "tagteam.log" in p.fix:
        return {"bash": "/usr/bin/open", "param1": "-t", "param2": f'"{state.path("tagteam.log")}"', "terminal": "false"}
    return {}


def _running_rows(r, now):
    """A running review's row and, one level down, what it is and each reviewer's progress."""
    run = CODE["running"]
    names = [r["author"], *r["reviewers"]]
    return [_sb_icons(f":{run['sf']}: {_dot(r['author'])} → {', '.join(map(_dot, r['reviewers']))}",
                      [run["hex"], *_agent_colors(names)], badge=_quote(_dur(now - r["started"])), color=TEXT),
            _sb(f"--{_doing(r)}", size=12, color=TEXT),
            _sb(f"--{_progress(r, now)}", size=12, color=TEXT)]


def _recent_row(r, now):
    """A finished review in a few words; its full summary is the tooltip and a click opens its run folder."""
    kind = KINDS[outcome(r)[0]]
    who = f"{_dot(r['author'])} → {', '.join(_dot(reviewer_label(r, n)) for n in r['reviewers']) or '—'}"
    words = (result(r) or f"{kind['icon']} {kind['label'].lower()}").split(" ", 1)[1]
    return _sb_icons(f"--{_when(r['ts'], now)}  :{kind['sf']}:  {who}  {words}",
                     [kind["hex"], *_agent_colors([r["author"], *r["reviewers"]])],
                     tooltip=_quote(f"{summary(r)} · {_mode(r)}"), bash="/usr/bin/open",
                     param1=f'"{state.path("runs", r["run_id"], "x").parent}"', terminal="false")


def _stat_rows(today, week, now):
    rows = [_sb(f"{_plural(len(today), 'review')} today", color=TEXT)]
    for key, label in (("author", "by author"), ("reviewers", "by reviewer")):
        if today:
            rows.append(_sb_icons(f"--{label}: {_counts(today, key, _dot)}",
                                  _agent_colors([k for k, _ in _tally(today, key)]), size=12, color=TEXT))
    head, *by = week_lines(now, _dot)
    return rows + (["-----"] if today else []) + [_sb(f"--{head}", size=12, color=TEXT)] + [
        _sb_icons(f"--{t}", _agent_colors([k for k, _ in _tally(week, "reviewers")]), size=12, color=TEXT) for t in by]


def render_swiftbar(now=None, recent=8):
    """SwiftBar plugin output. Title: the worst problem, then the code state (`■ ✗ 2`), or just the icon when all
    is well. Dropdown: one short row per problem, open issue and running review; the rest is in submenus."""
    now = now or time.time()
    running = active(now)
    found = problems(now)
    issues = open_issues(now)
    blocking = [x for x in issues if x[1].get("gate", "block") == "block"]
    advise = [x for x in issues if x[1].get("gate") == "advise"]
    worst = min((p.level for _, _, p in found), key=lambda lv: lv != "broken", default=None)
    code = (CODE["running"]["icon"] if running else f"{CODE['blocked']['icon']} {len(blocking)}" if blocking else
            f"{CODE['suggestions']['icon']} {len(issues)}" if issues else None)
    title = " ".join(x for x in (health.GLYPH.get(worst), code) if x)
    to_fix, suggested = f"{len(blocking)} to fix", _plural(len(advise), "suggestion")
    tip = "; ".join([_problem_text(label, p) for label, _, p in found][:3] + [to_fix] * bool(blocking) +
                    [suggested] * bool(advise)) or "all is well"
    lines = [_sb_icons(f":{BRAND['sf']}:" + (f" {title}" if title else ""), [BRAND["hex"]],
                       tooltip=_quote(f"tagteam: {tip}"), size=12, sfsize=11), "---"]
    for label, r, p in found:
        lines.append(_sb(_cut(health.line(p), 56), color=TAGTEAM[p.level]["hex"], tooltip=_quote(_problem_text(label, p)),
                         **({"badge": _quote(label)} if label else {}), **_fix_action(label, r, p)))
    if found:
        lines.append("---")
    lines += _section("blocked", to_fix, blocking) + _section("suggestions", suggested, advise)
    for r in running:
        lines += _running_rows(r, now)
    if running:
        lines.append("---")
    if notes := _minor_notes(now):
        lines.append(_sb(_plural(len(notes), "minor note"), color=TEXT))
        for label, f in notes:
            lines += _finding_rows(f, label, 1)
    today, week = _today_and_week(now)
    lines.append(_sb("Recent reviews", color=TEXT))
    lines += [_recent_row(r, now) for r in week[-recent:][::-1]] or [_sb("--none yet")]
    lines += [*_stat_rows(today, week, now), "---"]
    from . import install
    exe, *args = install.entry_argv()
    params = {f"param{i}": f'"{a}"' for i, a in enumerate([*args, "watch"], 1)}
    lines.append(_sb("Open live view", bash=f'"{exe}"', **params, terminal="true"))
    return "\n".join(lines)


def statusline_segment(raw):
    data = json.loads(raw or "{}")
    return segment("claude", data.get("session_id", ""), color=not os.environ.get("NO_COLOR"))


def main(argv):
    """`swiftbar` renders the menu bar item; otherwise print the status segment for Claude's status JSON on stdin.
    Never fails loudly."""
    try:
        if argv[:1] == ["swiftbar"]:
            print(render_swiftbar())
            return
        print(statusline_segment(sys.stdin.read()))
    except Exception:
        if argv[:1] == ["swiftbar"]:
            print("tagteam ⚠\n---\nfailed to render; see ~/.tagteam/state/tagteam.log")


if __name__ == "__main__":
    main(sys.argv[1:])
