"""Build reviewer prompts, run the reviewer CLIs in parallel (read-only), parse Findings."""
import concurrent.futures as cf
import json
import os
import re
import subprocess
import tempfile
import time
import tomllib
import traceback

from . import changes, harnesses, limits, quota, resources, state

KILL_GRACE_S = 5
RUBRICS = tomllib.loads(resources.text("rubrics.toml"))
QUOTA_ERR = re.compile(r"rate.?limit|quota|usage limit|too many requests|\b429\b|insufficient (credits|balance)|"
                       r"limit (reached|exceeded)|out of credits", re.I)
AUTH_ERR = re.compile(r"unauthori[sz]ed|not logged in|log ?in|\b40[13]\b|authenticat|credentials", re.I)


DENIED = re.compile(r'\{"action":\s*"([a-z_]+)"')     # agy's `denied_actions` entries
RETRY_AFTER_MS = re.compile(r'retryAfterMs\\*"\s*:\s*(\d+)')     # OpenCode's, raw or inside escaped JSON
MAX_QUOTA_MIN = 24 * 60


def _quota_minutes(text, default):
    """Honor the provider's retry-after (OpenCode sends `retryAfterMs`, hours on the free tier), within a day."""
    waits = [int(m) for m in RETRY_AFTER_MS.findall(text)]
    return min(MAX_QUOTA_MIN, max(default, max(waits) / 60000)) if waits else default


def _errors(stderr, stdout):
    """What the reviewer CLI itself said went wrong: stderr's tail and stdout's error lines (event streams)."""
    err_lines = [l for l in (stdout or "").splitlines()[-200:] if '"error"' in l or l.lower().startswith("error")]
    return (stderr or "")[-2000:] + "\n" + "\n".join(err_lines)[-4000:]


def _why(stderr, stdout):
    """The reason a reviewer failed: its stderr, else the last stdout line naming an error (not a trailing event)."""
    lines = (stdout or "").strip().splitlines()
    return ((stderr or "").strip() or next((l for l in reversed(lines) if "error" in l.lower()), "\n".join(lines)))[-500:]


def _tilde(path):
    """Out-of-repo artifacts are absolute paths; show them ~-relative so no prompt carries the home path."""
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + os.sep) else path


def build_prompt(reviewer, author, repo, intent, tasks, max_chars, prior=None, author_reply="", git_activity=(),
                 declined=None):
    parts = [RUBRICS["preamble"].format(reviewer=reviewer, author=author, repo=repo)]
    if intent:
        parts.append(f"The user's request this turn:\n<request>\n{intent[:4000]}\n</request>")
    if git_activity:
        parts.append("## Git activity this turn\nThe diffs below show only working-tree changes. The author also moved "
                     "these git refs (already done: commits, history rewrites, and pushes, which show up as "
                     "refs/remotes/* moves). Don't report as missing work that this already shows.\n"
                     + "\n".join(f"- {line}" for line in git_activity)[:4000])
    by_kind = {}                                     # several lenses on one kind share its files: send each diff once
    for t in tasks:
        by_kind.setdefault(t["kind"], (t["artifacts"], []))[1].append(RUBRICS["lens"][t["lens"]])
    n_arts = sum(len(arts) for arts, _ in by_kind.values()) or 1
    budget = max_chars // n_arts
    for kind, (arts, lenses) in by_kind.items():
        parts.append("\n".join([f"\n## Review task: {kind}", RUBRICS["kind"][kind], *lenses]))
        for a in arts:
            shown = _tilde(a["path"])
            d = a["diff"].replace(a["path"], shown)
            if len(d) > budget:
                d = d[:budget] + f"\n... [diff truncated; read {shown} for the rest]"
            parts.append(f"\n### {shown} ({a['status']}, {a['lines_changed']} lines changed)\n{d}")
    if prior:
        parts.append("\n## Round 2\nYou (or a peer) raised these findings last round. The author has since changed "
                     "the work. Re-check each: drop it if resolved or if the author's rebuttal is convincing; keep it "
                     "only if it still holds.\n" + json.dumps(prior, indent=1))
        if author_reply:
            parts.append(f"Author's reply:\n<reply>\n{author_reply[:4000]}\n</reply>")
    if declined:
        parts.append("\n## Declined earlier\nThe author declined these suggestions, with a reason. Don't raise one "
                     "again as a suggestion; raise it only as a blocker, with evidence the reason misses.\n"
                     + json.dumps([{k: d.get(k) for k in ("file", "line", "claim", "reason")} for d in declined], indent=1))
    parts.append(RUBRICS["output"])
    return "\n".join(parts)


def _spawn(argv, stdin, cwd, timeout):
    proc = subprocess.Popen(argv, cwd=cwd, env={**os.environ, "TAGTEAM_DEPTH": "1"}, text=True,
                            start_new_session=True, stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        stdout, stderr = proc.communicate(stdin, timeout=timeout)
        return stdout, stderr, proc.returncode, False
    except subprocess.TimeoutExpired:
        changes.kill_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired as e:       # something the kill missed still holds the pipes
            stdout, stderr = ((b or b"").decode(errors="replace") for b in (e.stdout, e.stderr))
        return stdout, stderr, proc.returncode, True


def _write_reads(workdir, reads, cwd):
    """reads.json: the files the reviewer's tool calls opened, repo-relative inside its checkout, else ~-relative."""
    root = os.path.realpath(cwd)
    real = sorted({os.path.realpath(p) for p in reads["paths"]})
    inside = [os.path.relpath(p, root) for p in real if p.startswith(root + os.sep)]
    state.write_json(os.path.join(workdir, "reads.json"), {
        "calls": reads["calls"], "files": inside, "outside": [_tilde(p) for p in real if not p.startswith(root + os.sep)]})


def run_one(agent, cfg, prompt, cwd, deadline, run_dir):
    workdir = tempfile.mkdtemp(prefix=f"{agent}-", dir=run_dir)
    with open(os.path.join(workdir, "prompt.txt"), "w") as f:     # what the reviewer saw, for replaying rubric changes
        f.write(prompt)
    t0 = time.time()
    reviewer, options = harnesses.get(agent).reviewer, cfg["reviewers"].get(agent, {})
    for attempt in (1, 2):
        argv, stdin, out_file = reviewer.argv(prompt, options, workdir, int(deadline - (time.time() - t0)), cwd)
        stdout, stderr, rc, timed_out = _spawn(argv, stdin, cwd, deadline - (time.time() - t0))
        result = None if timed_out else reviewer.parse(stdout, out_file)
        retryable = agent == "agy" and '"denied_actions"' in (stdout or "") and deadline - (time.time() - t0) > 60
        if result is not None or not retryable:
            break
        denied = ", ".join(sorted(set(DENIED.findall(stdout)))) or "a tool call"
        prompt += (f"\n\nYour previous attempt was denied {denied} and produced nothing. Run no shell commands and "
                   "read only files inside this checkout.")
    rec = {"reviewer": agent, "ok": result is not None, "timed_out": timed_out, "rc": rc, "attempts": attempt,
           "duration": round(time.time() - t0, 1)}
    try:
        usage = reviewer.usage(stdout, workdir)
    except Exception as e:                           # spend is best-effort; never fail a review over it
        state.log("usage parse failed", reviewer=agent, error=repr(e))
        usage = {}
    if usage:
        rec["usage"] = usage
    if reviewer.reads:                               # while the checkout still exists: paths are checked against it
        try:
            _write_reads(workdir, reviewer.reads(stdout, cwd), cwd)
        except Exception as e:                       # like usage: best-effort, never fails a review
            state.log("reads parse failed", reviewer=agent, error=repr(e))
    if "premium_requests" in usage:
        rec["cost"] = usage["premium_requests"]       # quota.py's 30d premium-request tally reads this
    if result is not None:
        limits.note_result(agent, True, cfg)
    else:
        rec["error"] = "timed out" if timed_out else _why(stderr, stdout)
        said = _errors(stderr, None if timed_out else stdout)   # a cut-off stdout may end mid-way through a file it read
        if QUOTA_ERR.search(said):
            rec["quota_error"] = True
            quota.cooldown(agent, _quota_minutes(said, cfg["limits"]["cooldown_min"] * 4))
        else:
            limits.note_result(agent, False, cfg)
    try:
        state.write_json(os.path.join(workdir, "result.json"), {"meta": rec, "result": result,
                                                                 "stdout_tail": (stdout or "")[-4000:],
                                                                 "stderr_tail": (stderr or "")[-4000:]})
    except OSError as e:                             # a record for debugging: the verdict stands without it
        state.log("reviewer result not saved", reviewer=agent, error=repr(e))
    return rec, result


def _run_or_fail(agent, cfg, prompt, cwd, deadline, run_dir):
    """run_one, with a crash (a CLI that won't start, output its parser chokes on) as that reviewer's failure: its
    peers' findings and the caller's read-only check must survive it."""
    t0 = time.time()
    try:
        return run_one(agent, cfg, prompt, cwd, deadline, run_dir)
    except Exception as e:
        state.log("reviewer crashed", reviewer=agent, error=repr(e), tb=traceback.format_exc()[-2000:])
        limits.note_result(agent, False, cfg)
        return {"reviewer": agent, "ok": False, "timed_out": False, "duration": round(time.time() - t0, 1),
                "error": f"{type(e).__name__}: {e}"[-500:]}, None


def run_all(jobs, cfg, cwd, run_dir, deadline, on_done=None):
    """jobs: {reviewer: prompt}; cwd is {reviewer: path}. Runs in parallel; returns {reviewer: (meta, result)}.

    on_done(reviewer, meta) is called from this thread as each reviewer finishes. It may return
    {name: (prompt, cwd, deadline)} to start more at once (a fallback: at most one per job); those land in the
    result too, and all are joined before this returns.
    """
    out = {}
    with cf.ThreadPoolExecutor(max_workers=max(1, 2 * len(jobs))) as ex:
        pending = {ex.submit(_run_or_fail, a, cfg, p, cwd[a], deadline, run_dir): a for a, p in jobs.items()}
        while pending:
            done, _ = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            for f in done:
                a = pending.pop(f)
                out[a] = f.result()
                more = on_done(a, out[a][0]) if on_done else None
                for n, (p, c, d) in (more or {}).items():
                    pending[ex.submit(_run_or_fail, n, cfg, p, c, d, run_dir)] = n
    return out
