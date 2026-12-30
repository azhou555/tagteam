"""Hook phase handlers: turn-start snapshots, touch ledger, turn-end review, plan gate."""
import contextlib
import dataclasses
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
import traceback
import uuid

from . import changes, classify, desktop, health, ledger, limits, live, quota, router, runner, sandbox, state, verdict
from .adapters import MARKER, HookEvent

BACKGROUND_NEXT = f"{MARKER} ⟳ Reviewing in the background; the result shows at your next prompt (live: tagteam " \
                  "watch)"


def _has_status_line(agent):
    from . import harnesses
    return harnesses.get(agent).author.has_status_line


def can_notice(ev):
    """Whether this event's harness shows a notice: Copilot, agy and OpenCode 2.x don't."""
    from . import harnesses
    return harnesses.get(ev.agent).author.can_notice and ev.notices


def alert(ev, since):
    """A harness that can't show notices gets the session's turn problem (from a run recorded since `since`) as a
    desktop notification instead."""
    last = live.last_run(ev.agent, ev.session_id)
    lines = [health.line(p) for p in health.problems(last, maintenance=False)] if last and last["ts"] >= since else []
    if lines:
        desktop.alert(ev.agent, ev.session_id, " · ".join(lines))


def _session_file(ev):
    return state.path("sessions", f"{limits.safe_session_key(ev.agent, ev.session_id)}.json")


IDE_CONTEXT = re.compile(r"\s*<(ide_opened_file|ide_selection|browser_instruction|system-reminder)\b[^>]*>.*?</\1>",
                         re.S)
NOT_FROM_USER = re.compile(r"\s*<(task-notification|agent-message)\b")


def intent(prompt, previous):
    """What the user asked, for reviewers: the harness's IDE context prefixes stripped, and a turn the harness
    started (a background task finishing, a subagent reporting back) keeps the previous request."""
    if NOT_FROM_USER.match(prompt):
        return previous
    while m := IDE_CONTEXT.match(prompt):
        prompt = prompt[m.end():]
    return prompt.strip()


def turn_start(ev, cfg):
    if ev.prompt.lstrip().startswith(MARKER):      # Copilot re-submits our block message as a prompt
        return None
    repo = changes.repo_root(ev.cwd)
    now = time.time()
    snap = changes.snapshot(repo) if repo else None
    with state.locked(_session_file(ev).stem):
        prev = state.read_json(_session_file(ev)) or {}
        prior = [_relative(f, prev.get("repo")) for f in prev.get("prior") or []]   # open until a verdict closes them
        advise = verdict.gated(prior, "advise")
        sent = set(prev.get("sent") or [])           # issue keys the author has already seen whole
        notice = prev.get("notice")                  # a background result not shown yet; the new session drops it
        since = prev.get("baseline_ts", prev.get("started", now))
        hold = prev.get("hold") or "pending_baseline" in prev          # pending_baseline: state from before hold
        keep = prev.get("repo") == repo and prev.get("baseline") and (hold or _ledger(
            ev, cfg, lambda: ledger.unreviewed(ev, repo, since), False))     # unreviewed work: the next review covers it
        base, ts, touched = (prev["baseline"], since, prev.get("touched", [])) if keep else (snap, now, [])
        state.write_json(_session_file(ev), {
            "turn_id": ev.turn_id or uuid.uuid4().hex[:12], "started": now, "cwd": ev.cwd, "repo": repo,
            "baseline": base, "baseline_ts": ts, "turn_baseline": base, "turn_baseline_ts": ts,   # baseline advances each round
            "refs": changes.refs(repo) if repo else {}, "hold": bool(keep and hold),
            "prompt": intent(ev.prompt, prev.get("prompt", "")), "round": 0, "touched": touched, "reviewed_digests": {}, "prior": prior,
            "carried": bool(prior), "owed": prev.get("owed"), "plan_rounds": 0, "plan_prior": [],
            "outside_touched": [p for p in touched if not changes.in_repo(p, repo)], "reverted_prior": [],
            "uncovered": prev.get("uncovered") or [] if keep else [],
            "dismissed": [_relative(f, repo) for f in prev.get("dismissed") or []] if prev.get("repo") == repo else [],
            "sent": sorted({verdict.key(f) for f in advise}),
        })
    _unstarted(ev).unlink(missing_ok=True)
    _ledger(ev, cfg, lambda: ledger.check_hooks(ev))
    if advise:
        return {"action": "context", "notice": notice,
                "message": verdict.suggestions(advise, sent, _session_file(ev).stem)}
    return {"action": "allow", "message": notice} if notice else None


def _unstarted(ev):
    return state.path("unstarted", _session_file(ev).name)


def start_failed(ev):
    """turn_start raised, so this turn has no baseline of its own. The session's last review point may still cover it
    (`missed_start` decides at Stop, once git answers): it becomes this turn's, with its own request, rounds and
    verdict cache. What was reviewed before it is no part of this turn, so the turn's whole diff starts there too."""
    if ev.prompt.lstrip().startswith(MARKER):        # our own block message, as in turn_start: not a new turn
        return
    sf = _session_file(ev)
    with state.locked(sf.stem):
        state.write_json(_unstarted(ev), {"ts": time.time()})
        s = state.read_json(sf)
        if s:
            state.write_json(sf, {**s, "turn_id": ev.turn_id or uuid.uuid4().hex[:12], "digests": {}, "round": 0,
                                  "prompt": intent(ev.prompt, s.get("prompt", "")), "hold": True,
                                  "carried": bool(s.get("prior")), "reverted_prior": [],
                                  "turn_baseline": s.get("baseline"),
                                  "turn_baseline_ts": s.get("baseline_ts", s.get("started")),
                                  "outside_touched": [p for p in s.get("touched", [])
                                                      if not changes.in_repo(p, s.get("repo"))]})


def missed_start(ev, repo):
    """For a Stop in `repo` (None: outside any) whose turn start failed with no earlier review point there to diff
    against: "new" the first time, "told" after that. None when the Stop can go on."""
    failed, s = state.read_json(_unstarted(ev)), state.read_json(_session_file(ev)) or {}
    if not failed or (s.get("repo") == repo and (s.get("baseline") or not repo)):
        return None
    state.write_json(_unstarted(ev), {**failed, "told": True})
    return "told" if failed.get("told") else "new"


def _ledger(ev, cfg, fn, fallback=None):
    """fn() when the ledger is on for this author. A ledger failure never fails a hook: it is logged and the caller
    gets `fallback`, which means acting as if there were no ledger."""
    try:
        if cfg["ledger"]["attribute"] and ev.agent in ledger.AUTHORS:
            return fn()
    except Exception as e:
        state.log("ledger error", phase=ev.phase, error=repr(e), tb=traceback.format_exc()[-2000:])
        if ev.phase in ("pre", "touch"):             # a call went unrecorded: this window can't vouch for ownership
            try:
                ledger.distrust(ev)
            except Exception:
                pass
    return fallback


def pre(ev, cfg):
    _ledger(ev, cfg, lambda: ledger.pre(ev, cfg))
    return None


def touch(ev, cfg):
    if ev.paths:
        with state.locked(_session_file(ev).stem):
            s = state.read_json(_session_file(ev))
            if s:
                s["touched"] = sorted(set(s["touched"]) | set(ev.paths))
                repo = s.get("repo")    # never reset: PostToolUse can't see the pre-edit state, so these can't prove a revert
                s["outside_touched"] = sorted(set(s.get("outside_touched", [])) | {
                    p for p in ev.paths if not changes.in_repo(p, repo)})
                state.write_json(_session_file(ev), s)
    if ev.call:                     # after the real work: a slow snapshot must not cost it the hook's timeout
        _ledger(ev, cfg, lambda: ledger.post(ev, cfg))
    return None


def collect(s, cfg):
    """This turn's artifacts: git diff since last review point + touched files outside the repo."""
    ignore = cfg["review"]["ignore"]
    arts, head = [], None
    repo = s.get("repo")
    if repo and s.get("baseline"):
        head = changes.snapshot(repo)
        arts = changes.diff_trees(repo, s["baseline"], head, ignore)
    outside = [p for p in s["touched"] if not changes.in_repo(p, repo)]
    arts += changes.outside_changes(outside, s["reviewed_digests"], ignore)
    return arts, head


def headroom_map(cfg):
    """Quota mode only, and only for listed agents: ordered mode never probes (Copilot's probe is `gh api`)."""
    if cfg["routing"]["mode"] != "quota":
        return {}
    agents = cfg["routing"]["quota"]["agents"]
    return {a: quota.headroom(a, cfg) for a in dict.fromkeys(cfg["reviewers"].get("use") or []) if a in agents}


def load_map(now):
    load = {}
    for r in state.read_jsonl(state.path("history.jsonl"), now - 86400):
        load[r["reviewer"]] = load.get(r["reviewer"], 0) + 1
    return load


def swap_root(text, root, new):
    """Replace `root` where it is a whole path (`<root>` or `<root>/...`, never `<root>-other`) with `new`;
    an empty `new` makes paths under `root` relative."""
    def sub(m):
        return new + m.group(1) if new else "" if m.group(1) else "."
    return re.sub(rf"(?<![\w./-]){re.escape(root)}(/|(?![\w-]|\.\w))", sub, text)


def _unsandbox(result, work):
    """Findings name files by their sandbox path; make them repo-relative so reviewers' findings merge and the
    author never sees a temp path. The temp dir may also be reported without macOS's /private prefix."""
    roots = [work] + ([work.removeprefix("/private")] if work.startswith("/private/") else [])
    for f in result["findings"]:
        for k in ("file", "claim", "evidence", "suggested_fix"):
            for root in roots:
                f[k] = swap_root(f[k], root, "")
        if f["file"]:                                # ./a.py and a.py are one file
            f["file"] = os.path.normpath(f["file"])


def completion(run):
    """The user's line when a review lets the turn through. With a status line (Claude Code) only a turn problem
    is worth one; elsewhere the result is too: `[tagteam] ✓ passed`."""
    parts = [health.line(p) for p in health.problems(run, maintenance=False)]
    if not _has_status_line(run["author"]):
        parts += [r] if (r := live.result(run)) else []
    return f"{MARKER} " + " │ ".join(parts) if parts else None


STATE_ERROR = limits.STATE_ERROR
SLOW_SETUP = "repo too slow to sandbox, see tagteam.log"
NO_SANDBOX = "no sandbox for a background review, see tagteam.log"
STILL_RUNNING = "earlier review still running"
# Nothing proves who changed shared git state or an unsandboxed tree: the run stops, nobody is disabled.
STOPPED = "git config or hooks changed during review, see tagteam.log"
STOPPED_IN_PLACE = "the repo changed during an unsandboxed review, see tagteam.log"
STOPS_TO_ESCALATE = 3


def _git_activity(s):
    repo = s.get("repo")
    return changes.ref_activity(repo, s["refs"], changes.refs(repo)) if repo and "refs" in s else []


def _clock():
    return time.monotonic()


def _run_record(ev, cfg, s, run_tag, round_no, confirm, **kw):
    """The runs.jsonl line for a run with no verdict yet. `prior` counts the issues open going in."""
    run_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:4]
    return {"ts": time.time(), "run_id": run_id, "author": ev.agent, "session_id": ev.session_id, "tag": run_tag,
            "round": round_no, "max_rounds": cfg["limits"]["max_rounds_per_turn"], "prior": len(s.get("prior") or []),
            "confirm": confirm, "mode": "block", "reviewers": [], "action": "allow", "blocking": 0, "suggestions": 0,
            "advisory": 0, "failed": [], "duration": 0.0, **kw}


def review(ev, cfg, s, artifacts, round_no, run_tag, lock, confirm=False, rebuttal=False, started=None, mode="block",
           pinned=None, owned=None):
    """Guard, route, run, decide. The caller holds the session lock (`lock` says how that went). Returns
    (action, message, run_dir, open_issues, owed); message is the block reason or, on allow, a one-line completion
    notice. open_issues are the findings still open afterwards (each with its gate), or None when no reviewer
    gave a verdict. owed are the [slot, path] pairs a failed reviewer left unreviewed, which a retry can still
    cover; None leaves the session's owed pairs as they were. `mode` is the gate of a new non-blocker finding. `pinned` = (tree, git_activity) taken at turn
    end marks a background review: the author works on meanwhile, so the live repo is not this review's.
    run_dir None means no run was spawned: a block is a re-issued one, an allow with open issues is a re-issued
    block on the confirm round, an allow with a message and none is a state-error notice, and an allow without a message is a silent skip. `confirm` marks the review after the last fix
    round, which can never block. `rebuttal` marks a re-review of an unchanged diff against the author's reply.
    `started` is the `_clock()` reading when the hook began work; setup since then comes out of the deadline.
    `owned` is the set of artifact paths the session's own tool calls changed (None: all of them); findings
    elsewhere are suggestions."""
    if lock != limits.HELD:
        state.log("session lock failed, not reviewing", author=ev.agent, session=ev.session_id)
        run = _run_record(ev, cfg, s, run_tag, round_no, confirm, reason=STATE_ERROR, mode=mode)
        live.record_run(run)
        return "allow", completion(run), None, None, None
    paths = {a["path"] for a in artifacts}           # a suggestion is re-checked only with its own file
    kept = [f for f in verdict.gated(s.get("prior") or [], "advise") if f["file"] and f["file"] not in paths]
    action, msg, run_dir, open_issues, owed = _review(
        ev, cfg, {**s, "prior": [f for f in s.get("prior") or [] if f not in kept]}, artifacts, round_no, run_tag,
        confirm, rebuttal, _clock() if started is None else started, mode, pinned, owned)
    kept = [f for f in kept if not _gone(f, s.get("repo"))]
    return action, msg, run_dir, None if open_issues is None else open_issues + kept, owed


def _session_guard(ev, wait, handler, *args, busy=None, lane=""):
    """Run handler(*args, lock, fd) holding this session's lock for `lane`. A review already running in it (a
    background one) is waited for, up to `wait` seconds; then busy() answers instead."""
    with limits.session_lock(ev.agent, ev.session_id + lane, wait) as (lock, fd):
        if lock == limits.BUSY:
            state.log("earlier review still running for this session; not reviewing", author=ev.agent,
                      session=ev.session_id)
            return busy() if busy else None
        return handler(*args, lock, fd)


def _review(ev, cfg, s, artifacts, round_no, run_tag, confirm, rebuttal, started, mode, pinned, owned):
    now = time.time()
    rv = cfg["review"]
    groups = {}
    annotated = classify.annotate(artifacts, cfg)
    for a in annotated:
        groups.setdefault(a["kind"], []).append(a)
    owing = (s.get("uncovered") or []) + [p for f in verdict.gated(s.get("prior") or []) for p in f.get("pairs") or []]
    held = {tuple(slot.split("/", 1)) for slot, path in owing   # owed by a partial review, or the slot an open
            if any(a["path"] == path for a in groups.get(slot.split("/", 1)[0], []))}   # blocker needs to close
    key, dig = _session_file(ev).stem, limits.digest(annotated, ev.last_message if rebuttal else "")
    seen = limits.remembered(key, dig)
    if seen:
        state.log("same diff already reviewed; not reviewing again", author=ev.agent, action=seen["action"], round=round_no)
        if seen["action"] == "block":                # no reviewer spawned, but the status must show this round
            final = confirm                          # the last word can't block: record what is still open
            run = _run_record(ev, cfg, s, run_tag, round_no, confirm, action="allow" if final else "block", mode=mode,
                              assignments=[], blocking=len(verdict.gated(seen["blocking"])),
                              suggestions=len(verdict.gated(seen["blocking"], "advise")))
            live.record_run(run)
            if final:
                return "allow", completion(run), None, seen["blocking"], []
            return "block", seen["message"], None, seen["blocking"], []
        return "allow", None, None, [], []
    unreadable = [f for f, v in (("disabled.json", limits.disabled()), ("cooldowns.json", quota.cooldowns())) if v is None]
    if unreadable:                                   # a safety list we can't read fails closed
        state.log("reviewer safety state unreadable; not reviewing (tagteam doctor --clear resets it)", files=unreadable)
        hm, (plan, reason) = {}, ({}, STATE_ERROR)
    else:
        hm = headroom_map(cfg)
        plan, reason = router.route(ev.agent, groups, cfg, hm, load_map(now), held)
    listed = cfg["reviewers"].get("use") or []
    stray = [r for r in plan if r not in listed]
    if stray:                                        # last line of defence: only the user's list ever sees code
        state.log("router planned unlisted reviewers; dropped", reviewers=stray)
        plan = {r: ts for r, ts in plan.items() if r in listed}
        reason = reason or (None if plan else "no eligible reviewer")
    run = _run_record(ev, cfg, s, run_tag, round_no, confirm, ts=now, mode=mode)
    run_id = run["run_id"]
    refused = plan and limits.reserve(run_id, f"{ev.agent}:{ev.session_id}", now, cfg)
    if refused:
        plan, reason = {}, refused
    run["reviewers"] = list(plan)
    assigned = {(t["kind"], t["lens"]): r for r, ts in plan.items() for t in ts}
    gap = reason or (router.unfilled(ev.agent, cfg, hm) if len(assigned) < len(router.expected(groups, rv, held))
                     else None)
    run["assignments"] = [{"kind": k, "lens": lens, "reviewer": assigned.get((k, lens))} | (
        {} if (k, lens) in assigned else {"outcome": "excluded", "reason": gap})
        for k, lens in router.expected(groups, rv, held)]
    run_dir = state.path("runs", run_id, "x").parent
    run_dir.mkdir(parents=True, exist_ok=True)
    request = {"run_id": run_id, "tag": run_tag, "author": ev.agent, "session_id": ev.session_id,
               "repo": s.get("repo"), "round": round_no, "intent": s.get("prompt", ""), "headroom": hm,
               "assignments": {r: [{"kind": t["kind"], "lens": t["lens"], "paths": [a["path"] for a in t["artifacts"]]}
                               for t in ts] for r, ts in plan.items()},
               "artifacts": [{k: a[k] for k in ("path", "kind", "status", "lines_changed", "risk")} for a in artifacts]}
    state.write_json(run_dir / "request.json", request)
    if reason:
        run["reason"] = reason
    if not plan:
        state.log("not reviewed", run_id=run_id, reason=reason, headroom=hm)
        live.record_run(run)
        return "allow", completion(run), run_dir, None, []
    repo = s.get("repo")
    if pinned:                                       # only shared git config/hooks are still the reviewers' to break
        before, git_activity = pinned
        watch = sandbox.Watch(repo, None)
    else:
        git_activity = _git_activity(s)
        outside = sorted({p for p in s.get("touched", []) if os.path.isabs(p)} | {a["path"] for a in artifacts if os.path.isabs(a["path"])})
        before = changes.snapshot(repo) if repo else None
        watch = sandbox.Watch(repo, before, [p for p in outside if not changes.in_repo(p, repo)])
    stale_s = sandbox.stale_s(cfg)
    with sandbox.checkouts(repo, before, list(plan), repo or ev.cwd, stale_s) as works, contextlib.ExitStack() as more:
        setup = _clock() - started                   # snapshots, stale sweep, worktree adds: all inside the hook timeout
        skip = (SLOW_SETUP if setup > min(60, rv["deadline_s"] / 2) else
                NO_SANDBOX if pinned and any(works[r] == (repo or ev.cwd) for r in plan) else None)
        if skip:
            state.log("not reviewing", run_id=run_id, reason=skip, setup_s=round(setup, 1))
            run.update(reviewers=[], reason=skip)
            live.record_run(run)
            return "allow", completion(run), run_dir, None, []
        deadline = rv["deadline_s"] - setup
        def ask(r):                                  # intent, replies and findings may quote the real path
            p = runner.build_prompt(r, ev.agent, works[r], s.get("prompt", ""), plan[r], rv["max_diff_chars"],
                                    prior=s.get("prior") or None, author_reply=ev.last_message,
                                    declined=s.get("dismissed") or None,
                                    git_activity=git_activity)
            return swap_root(p, repo, works[r]) if repo else p
        jobs = {r: ask(r) for r in plan}
        with live.tracking({"run_id": run_id, "author": ev.agent, "session_id": ev.session_id, "tag": run_tag,
                            "round": round_no, "max_rounds": cfg["limits"]["max_rounds_per_turn"], "reviewers": list(plan),
                            "prior": run["prior"], "mode": mode, "background": bool(pinned), "started": now,
                            "expires": now + deadline + 60}) as update:
            t_run, subs = _clock(), {}

            def done(bad, meta):                     # on this thread, so plan/works/run change one at a time
                update(bad, meta)
                if bad in subs or meta.get("ok") or meta.get("timed_out"):   # no chains; a timeout used the time
                    return None
                new = None
                try:
                    new = deadline - (_clock() - t_run) >= 90 and router.fallback(ev.agent, cfg, set(plan), hm)
                    if not new:
                        return None
                    work = more.enter_context(sandbox.checkouts(repo, before, [new], repo or ev.cwd, stale_s))[new]
                    if pinned and work == (repo or ev.cwd):          # a background review never reads the live tree
                        state.log("fallback skipped: no sandbox", run_id=run_id, fallback=new, failed=bad)
                        return None
                    works[new], plan[new] = work, plan[bad]
                    prompt = ask(new)
                    update(new, None)
                except Exception as e:               # a fallback must never cost the write checks below
                    if new:
                        plan.pop(new, None)
                    state.log("fallback not started", run_id=run_id, failed=bad, error=repr(e))
                    return None
                subs[new] = bad
                state.log("reviewer failed fast; handing its work on", run_id=run_id, fallback_for={new: bad})
                run.update(fallback_for=subs, reviewers=run["reviewers"] + [new])
                return {new: (prompt, work, deadline - (_clock() - t_run))}
            outcomes = runner.run_all(jobs, cfg, works, run_dir, deadline, on_done=done)
        wrote = {r: sandbox.dirty(works[r], before) for r in plan if works[r] != (repo or ev.cwd)}
        guilty = {r: f"wrote in its sandbox: {', '.join(w[:5])}" for r, w in wrote.items() if w}
    seen = watch.after()
    in_place = any(works[r] == (repo or ev.cwd) for r in plan)
    stopped = STOPPED if seen["git"] else (
        STOPPED_IN_PLACE if in_place and (seen["repo"]["tree"] or seen["outside"]) else None)
    changed = [] if pinned else seen["repo"]["tree"] + seen["repo"]["refs"] + seen["repo"]["config"] + seen["outside"]
    if guilty:
        state.log("REVIEWER WROTE OUTSIDE READ-ONLY; disabled", run_id=run_id, reviewers=list(guilty),
                  why=guilty, git=seen["git"], outside=seen["outside"], tree=seen["repo"]["tree"][:50],
                  refs=seen["repo"]["refs"])
        for r, why in guilty.items():
            limits.disable(r, f"{why} (run {run_id})", run_id=run_id, repo=repo)
        run["disabled"] = list(guilty)
    if changed:
        state.log("repo changed during review", run_id=run_id, blamed=list(guilty), tree=seen["repo"]["tree"][:50],
                  refs=seen["repo"]["refs"], config=seen["repo"]["config"], outside=seen["outside"])
        run["real_repo_changed"] = changed
    with state.locked("history"):                    # spend counts whether or not the run stops
        for r, (meta, _) in outcomes.items():
            state.append_jsonl(state.path("history.jsonl"),
                               {"ts": now, "run_id": run_id, "author": ev.agent, **meta,
                                "kinds": [t["kind"] for t in plan[r]]})
    run["usage"] = {r: meta["usage"] for r, (meta, _) in outcomes.items() if meta.get("usage")}
    in_a_row = _count_stop(repo or ev.cwd, bool(stopped))
    if stopped:
        state.log("review stopped: change nobody can attribute", run_id=run_id, git=seen["git"],
                  tree=seen["repo"]["tree"][:50], outside=seen["outside"], in_a_row=in_a_row)
        run.update(reason=stopped, stopped_reviewers=run["reviewers"], reviewers=[],
                   duration=round(time.time() - now, 1))
        if in_a_row >= STOPS_TO_ESCALATE:
            run["stops_in_a_row"] = in_a_row
        live.record_run(run)
        if run_tag == "turn":                        # the change stays unreviewed: the next turn covers it
            _write_back(_session_file(ev), s.get("turn_id"), lambda cur: cur.update(hold=True), lambda cur: _reopen(cur, s))
        return "allow", completion(run), None, None, None
    results = {r: res for r, (_, res) in outcomes.items()}
    for r, res in results.items():
        if res:                                      # one spelling per file, then a declined suggestion returns
            _unsandbox(res, works[r])                # only as a blocker
            res["findings"] = _declined(res["findings"], s.get("dismissed"))
        if res:
            _attribute(res["findings"], plan[r])
    failed = [r for r, res in results.items() if res is None]
    covered = _coverage(run["assignments"], outcomes, subs)
    full = all((a["kind"], a["lens"]) in covered for a in run["assignments"])
    owed = sorted([f"{a['kind']}/{a['lens']}", art["path"]] for a in run["assignments"]
                  if a["reviewer"] and (a["kind"], a["lens"]) not in covered for art in groups[a["kind"]])
    pairs = {(f"{k}/{lens}", a["path"]) for k, lens in covered for a in groups[k]}
    earlier = [p for p in s.get("uncovered") or [] if any(a["path"] == p[1] for a in groups.get(p[0].split("/")[0], []))]
    before = {tuple(p) for p in earlier}
    if any(p in pairs for p in before):              # the retry got through some of what was owed: what a short
        owed = [list(p) for p in sorted({tuple(p) for p in owed} | (before - pairs))]   # pool left stays owed
    else:                                            # a retry that got nowhere drops it (▲, not an endless hold)
        owed = [p for p in owed if tuple(p) not in before]
    action, issues, advisory = verdict.decide(results, cfg, round_no, mode, s.get("prior") or [], owned)
    reviewed = {os.path.normpath(a["path"]) for a in annotated}
    if covered:                                      # what nobody re-checked stays open, and a blocker still blocks
        for f in s.get("prior") or []:
            if _rechecked(f, pairs, reviewed, full) or _gone(f, repo):
                continue
            match = next((i for i in issues if verdict.same(f, i)), None)
            if match is None:
                issues.append(f)
            elif verdict.gated([f]):                 # a repeat can't demote a blocker nobody re-checked, and only
                match.update(gate="block", pairs=f.get("pairs") or [])   # the slots that raised it can close it
        if verdict.gated(issues) and round_no <= cfg["limits"]["max_rounds_per_turn"]:
            action = "block"
    msg = verdict.message(plan, issues, advisory, round_no, cfg["limits"]["max_rounds_per_turn"], failed)
    if full:                                         # a partial verdict must not suppress the missing review
        limits.remember(key, dig, action, issues, msg, s.get("turn_id"))
    blocking, suggestions = verdict.gated(issues), verdict.gated(issues, "advise")
    state.write_json(run_dir / "verdict.json", {"action": action, "blocking": blocking, "suggestions": suggestions,
                                                "advisory": advisory, "failed": failed, "message": msg})
    run.update(action=action, blocking=len(blocking), suggestions=len(suggestions), advisory=len(advisory),
               failed=failed, duration=round(time.time() - now, 1))
    live.record_run(run)
    open_issues = issues if covered else None
    return action, msg if action == "block" else completion(run), run_dir, open_issues, owed


def _attribute(findings, tasks):
    """Tag each finding with the [slot, path] pairs that raised it: its file's kind and the lenses this reviewer
    held for that kind. A finding on no reviewed file gets none."""
    for f in findings:
        file = os.path.normpath(f["file"]) if f["file"] else None
        f["pairs"] = sorted([f"{t['kind']}/{t['lens']}", a["path"]] for t in tasks for a in t["artifacts"]
                            if file and os.path.normpath(a["path"]) == file)


def _coverage(assignments, outcomes, subs):
    """Record each assignment's outcome and the fallback that finished it; return the (kind, lens) slots that
    got a usable verdict."""
    for a in assignments:
        r = a["reviewer"]
        if not r or r not in outcomes:
            continue
        meta = outcomes[r][0]
        if outcomes[r][1] is not None:
            a["outcome"] = "ok"
        elif meta.get("timed_out"):
            a.update(outcome="timeout", seconds=meta.get("duration"))
        else:
            err = meta.get("error") or ""
            a.update(outcome="auth" if runner.AUTH_ERR.search(err) else "error", reason=err[-200:])
        by = next((n for n, bad in subs.items() if bad == r and outcomes.get(n, (None, None))[1] is not None), None)
        if a["outcome"] != "ok" and by:
            a["covered_by"] = by
    return {(a["kind"], a["lens"]) for a in assignments if a.get("outcome") == "ok" or a.get("covered_by")}


def _rechecked(f, covered, reviewed, full):
    """A verdict closes an open finding when one of its [slot, path] pairs was covered this run. A finding on a
    file this run didn't review stays open: an unrelated diff never re-checks it. A fileless one closes on any fully
    covered verdict, a legacy one (a file, no pairs) on a fully covered verdict that reviewed its file."""
    if any(tuple(p) in covered for p in f.get("pairs") or []):
        return True
    if not f.get("file"):
        return full
    return full and not f.get("pairs") and os.path.normpath(f["file"]) in reviewed


def _relative(f, repo):
    """A finding saved with an absolute path inside its repo (older versions did) names it repo-relative."""
    file = f.get("file")
    if not (file and repo and os.path.isabs(file)):
        return f
    real, root = os.path.realpath(file), os.path.realpath(repo)
    return {**f, "file": os.path.relpath(real, root)} if real.startswith(root + os.sep) else f


def _gone(f, repo):
    """A finding on a file that no longer exists, or that git ignores (a scratch worktree), can't be re-checked."""
    if not f.get("file") or not repo or f["file"].startswith("("):   # "(proposed plan)" is no file
        return False
    path = f["file"] if os.path.isabs(f["file"]) else os.path.join(repo, f["file"])
    if not os.path.lexists(path):                    # a dangling tracked symlink is still a file
        return True
    owner = changes.repo_root(os.path.dirname(path), strict=False) or repo     # a nested worktree judges its own files
    return subprocess.run(["git", "-C", owner, "check-ignore", "-q", path], capture_output=True).returncode == 0


def dismiss(repo, where, reason, session=None):
    """The author declines an open suggestion at `where` (file:line, as listed) with a reason: it leaves the open
    list, reviewers see the reason, and a later review raising it again as a suggestion doesn't reopen it."""
    if not reason.strip():
        raise ValueError("a reason is required: reviewers read it")
    files = [state.path("sessions", f"{session}.json")] if session else sorted(state.path("sessions").glob("*.json"))
    at = lambda s, gate: [f for f in verdict.gated(s.get("prior") or [], gate) if verdict.loc(f) == where]
    mine = [(sf, s) for sf in files if (s := state.read_json(sf) or {}) and (session or s.get("repo") == repo)]
    found = [sf for sf, s in mine if at(s, "advise")] or [sf for sf, s in mine if at(s, "block")][:1]
    if not found:
        raise ValueError(f"no open suggestion at {where}" + (f" in session {session}" if session else " in this repo"))
    if len(found) > 1:
        raise ValueError(f"{where} is open in more than one session; pass --session "
                         + " or ".join(sf.stem for sf in found))
    sf = found[0]
    with state.locked(sf.stem):
        s = state.read_json(sf) or {}
        hit = at(s, "advise")
        if not hit:
            raise ValueError(f"{where} is blocking: argue it in your reply instead; reviewers read it")
        s["prior"] = [f for f in s["prior"] if f not in hit]
        s["dismissed"] = (s.get("dismissed") or []) + [{**f, "reason": reason.strip(), "dismissed": time.time()}
                                                       for f in hit]
        state.write_json(sf, s)
    return sf.stem, len(hit)


def _reopen(cur, s):
    """A background review stopped after the next turn began: that turn's baseline already holds the stopped
    change, so move it back to the stopped turn's baseline while it has not reviewed anything yet."""
    if cur.get("repo") == s.get("repo") and cur.get("round") == 0 and s.get("baseline"):
        ts = s.get("baseline_ts", s.get("started"))
        cur.update(baseline=s["baseline"], turn_baseline=s["baseline"], baseline_ts=ts, turn_baseline_ts=ts, hold=True,
                   touched=sorted(set(cur.get("touched", [])) | set(s.get("touched", []))))


def _count_stop(repo, stopped):
    """Consecutive stopped runs in this repo: nobody is disabled for a stop, so a repeat must at least be loud."""
    with state.locked("stops"):
        counts = state.read_json(state.path("stops.json")) or {}
        counts[repo] = counts.get(repo, 0) + 1 if stopped else 0
        state.write_json(state.path("stops.json"), {k: v for k, v in counts.items() if v})
    return counts[repo]


def wanted(ev, cfg, artifacts):
    """Author and trigger filters: False means this change is nobody's business, so no run and no notice."""
    if ev.agent not in cfg["authors"]["review"]:
        return False
    return bool({a["kind"] for a in classify.annotate(artifacts, cfg)} & set(cfg["triggers"]["kinds"]))


def _write_back(sf, turn_id, update, carry=None):
    """update(session) and save it, unless a new turn has started since the review began: its fresh session
    state wins, and only carry(session), when given, applies to it (the open issues)."""
    with state.locked(sf.stem):
        cur = state.read_json(sf)
        if not cur:
            return
        if cur.get("turn_id") != turn_id:
            state.log("new turn started during review; session state not updated", session=sf.stem,
                      reviewed_turn=turn_id, current_turn=cur.get("turn_id"))
            if carry:
                carry(cur)
                state.write_json(sf, cur)
            return
        update(cur)
        state.write_json(sf, cur)


def _declined(issues, dismissed):
    """Issues minus repeats of a suggestion the author declined; one raised as a blocker comes back."""
    return [i for i in issues or [] if i.get("severity") == "blocker" or not any(verdict.same(i, d) for d in dismissed or [])]


def _carry(open_issues, owed=None):
    return lambda cur: cur.update(prior=_declined(open_issues, cur.get("dismissed")),
                                  carried=bool(open_issues) or cur.get("carried", False), owed=owed)


def turn_end(ev, cfg):
    _ledger(ev, cfg, lambda: ledger.check_hooks(ev))     # also for a Stop that returns before it labels any change
    _ledger(ev, cfg, lambda: ledger.settle(ev))          # before this Stop's snapshot, which then holds all they wrote
    return _session_guard(ev, cfg["review"]["deadline_s"], _turn_end, ev, cfg, busy=lambda: _still_running(ev, cfg))


def _still_running(ev, cfg):
    """The wait ran out: say so, and keep this turn's review point so the next turn's review covers it too."""
    sf = _session_file(ev)
    s = state.read_json(sf)
    if not s:
        return None
    run = _run_record(ev, cfg, s, "turn", s["round"] + 1, False, reason=STILL_RUNNING)
    live.record_run(run)
    _write_back(sf, s.get("turn_id"), lambda cur: cur.update(hold=True))
    return {"action": "allow", "message": completion(run)}


def _turn_end(ev, cfg, lock, fd):
    started = _clock()
    sf = _session_file(ev)
    s = state.read_json(sf)
    if not s:
        return None                                  # hooks installed mid-session: no baseline yet
    if s.get("owed") and s["round"] == 0:
        return _owed(ev, cfg, s, sf)
    m = cfg["limits"]["max_rounds_per_turn"]
    head_ts = time.time()
    artifacts, head = collect(s, cfg)
    t = _clock()
    labels = _owners(ev, cfg, s, s.get("baseline"), s.get("baseline_ts", s["started"]), head, artifacts)
    extra, extra_labels = _ledger(ev, cfg, lambda: ledger.worktree_artifacts(
        ev, s, s.get("baseline_ts", s["started"]), cfg["review"]["ignore"]), ([], {}))
    artifacts += extra
    if labels is not None:
        labels.update(extra_labels)
    started += _clock() - t                          # the ledger's time never comes out of the reviewers' setup budget
    changed = sum(a["lines_changed"] for a in artifacts)
    prior = s.get("prior") or []
    if not prior and changed and s.get("reverted_prior"):
        prior = s["reverted_prior"]                  # a redo of reverted work: the issues are open again
    round_no = s["round"] + 1
    confirm = round_no == m + 1 and bool(prior)      # the last word on the issues still open; it can't block
    if round_no > m and not confirm:
        return None
    whole, worktree_labels = None, {}                # the turn's whole change so far, for rebuttals and the revert check
    if prior and ev.agent in cfg["authors"]["review"]:
        ignore, repo = cfg["review"]["ignore"], s.get("repo")
        outside = changes.outside_changes(s.get("outside_touched", []), {}, ignore)
        if repo and s.get("turn_baseline") and head:
            worktrees, worktree_labels = _ledger(ev, cfg, lambda: ledger.worktree_artifacts(
                ev, s, s.get("turn_baseline_ts", s["started"]), ignore), ([], {}))
            whole = changes.diff_trees(repo, s["turn_baseline"], head, ignore) + outside + worktrees
            if not whole and not s.get("carried") and not changes.ref_activity(repo, s.get("refs", {}), changes.refs(repo)):
                return _reverted(ev, cfg, s, sf, round_no, head, head_ts)   # carried issues: undoing this turn fixes nothing
        elif outside:
            whole = outside
    rebuttal = changed == 0 and bool(prior)
    if rebuttal:                                     # no fix: the author may be answering, so recheck the turn's whole diff
        if not whole:
            _nothing_to_review(sf, s, head, head_ts, artifacts)
            state.log("rebuttal not re-checked (nothing to diff)", author=ev.agent, session=ev.session_id)
            return None
        artifacts, changed = whole, sum(a["lines_changed"] for a in whole)
        labels = _owners(ev, cfg, s, s.get("turn_baseline"), s.get("turn_baseline_ts", s["started"]), head, whole)
        if labels is not None:
            labels.update(worktree_labels)
    elif changed == 0:
        _nothing_to_review(sf, s, head, head_ts, artifacts)
        return None
    # Round 1 skips trivial edits; later rounds and carried issues re-check any fix, however small.
    if (not rebuttal and s["round"] == 0 and not prior and changed < cfg["triggers"]["min_changed_lines"]) \
            or not wanted(ev, cfg, artifacts):       # skipped by choice: the next review starts after this change
        _write_back(sf, s.get("turn_id"), lambda cur: _advance(cur, head, head_ts, artifacts))
        return None
    owned = None if labels is None or all(v == "own" for v in labels.values()) else _owned(s, labels, prior)
    mode = _mode(cfg, artifacts, prior, owned)
    # A confirm can't block either, so the author doesn't wait for it; it still spends its round.
    if ((mode == "advise" or confirm) and s.get("repo") and head and lock == limits.HELD and cfg["reviewers"].get("use")
            and _start_background(ev, cfg, s, artifacts, head, head_ts, rebuttal, fd, round_no if confirm else None, mode,
                                  owned)):
        if confirm:
            _write_back(sf, s.get("turn_id"), lambda cur: cur.update(round=round_no))
        return {"action": "allow", "message": None if _has_status_line(ev.agent) else BACKGROUND_NEXT}
    action, msg, run_dir, open_issues, owed = review(ev, cfg, s, artifacts, round_no, "turn", lock, confirm, rebuttal,
                                                     started, mode, owned=owned)
    if run_dir is None and action == "allow" and not open_issues:   # no round spent: diff already passed, or a state-error notice
        return {"action": action, "message": msg} if msg else None

    if open_issues is None:                          # no verdict: what was open (reopened by a redo, too) stays
        open_issues = prior                          # open, even after a confirm round; the next change re-checks it
    elif confirm:                                    # the last word on the blocking cycle: what's left stays a suggestion
        open_issues = verdict.demote(open_issues)

    def advance(cur):
        cur["round"] = round_no
        cur["prior"], cur["reverted_prior"] = _declined(open_issues, cur.get("dismissed")), []
        if action == "block":                        # the block message carried every issue whole
            _sent(cur, open_issues)
        if owed:
            _owe(cur, s, owed)
        else:
            _advance(cur, head, head_ts, artifacts)  # next round reviews only the fix delta

    def carry(cur):
        _carry(open_issues, s.get("owed"))(cur)
        if owed:
            _owe(cur, s, owed)
    _write_back(sf, s.get("turn_id"), advance, carry)
    state.log("review", run=str(run_dir), action=action, author=ev.agent, round=round_no)
    return {"action": action, "message": msg}


def _owners(ev, cfg, s, base, since, head, artifacts):
    """{artifact path: own | foreign | unattributed}, or None: every change counts as the session's own."""
    return _ledger(ev, cfg, lambda: ledger.owners(ev, cfg, s, base, since, head, artifacts))


def _owned(s, labels, prior):
    """Paths whose findings may block: own files, files still carrying an open blocker (a fix round that left them
    alone must not release it), each also as an absolute path for a reviewer that quotes one. None (a finding naming
    no file can block too) is the caller's case when every file is own."""
    repo = s.get("repo")
    roots = {repo, os.path.realpath(repo)} if repo else set()

    real_repo = os.path.realpath(repo) if repo else None

    def aliases(p):                                  # the directories resolve, a symlink itself stays the link
        p = os.path.normpath(p)
        n = ledger.norm(p) if os.path.isabs(p) and real_repo else None
        inside = n and n.startswith(real_repo + os.sep)
        return {p, os.path.relpath(n, real_repo)} if inside else {p}
    rel = {p for p, v in labels.items() if v == "own"}.union(
        *(aliases(f["file"]) for f in verdict.gated(prior) if f.get("file")))
    return rel | {os.path.join(r, p) for r in roots for p in rel if not os.path.isabs(p)}


def _digests(artifacts):
    return {a["path"]: changes.file_digest(a["path"]) for a in artifacts if os.path.isabs(a["path"])}


def _advance(cur, head, head_ts, artifacts, digests=None):
    """The review point moves past what a Stop saw: reviewed, or skipped by choice. `digests` are the outside
    files' digests as that Stop saw them (default: now)."""
    if head:
        cur.update(baseline=head, baseline_ts=head_ts)
    cur["reviewed_digests"].update(_digests(artifacts) if digests is None else digests)
    cur["touched"] = []
    cur["uncovered"] = []
    cur.pop("hold", None)


def _nothing_to_review(sf, s, head, head_ts, artifacts):
    """The review point moves past a Stop that saw no change, so a command that wrote nothing no longer holds it."""
    if head and not artifacts:
        _write_back(sf, s.get("turn_id"), lambda cur: cur.update(baseline=head, baseline_ts=head_ts))


def _owe(cur, s, owed):
    """A failed reviewer left `owed` ([slot, path] pairs) unreviewed: the review point stays where `s` had it, so
    the next Stop sees those changes again and routes those slots, even when nothing changed since."""
    cur["uncovered"] = owed
    if cur.get("baseline") == s.get("baseline"):
        cur["hold"] = True
    else:                                            # a new turn began: move it back to the owed review point
        _reopen(cur, s)


def _mode(cfg, artifacts, prior, owned=None):
    """block: the author waits for the verdict. A blocking cycle stays blocking until a verdict closes it. Only the
    session's own changes can make a run blocking: another writer's never keeps it waiting."""
    rv, groups = cfg["review"], {}
    for a in classify.annotate([a for a in artifacts if owned is None or a["path"] in owned], cfg):
        groups.setdefault(a["kind"], []).append(a)
    blocks = verdict.gated(prior) or any(rv["blocking"][router.tier(k, arts, rv)] for k, arts in groups.items())
    return "block" if blocks else "advise"


def _detach(argv, fd):
    """Start argv in its own session, holding `fd`: the same open session lock, so it stays held after this hook
    exits, with no gap, until the child exits."""
    subprocess.Popen(argv, cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),   # finds this tagteam
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, pass_fds=(fd,))


def _start_background(ev, cfg, s, artifacts, head, head_ts, rebuttal, fd, confirm_round=None, mode="advise", owned=None):
    """Hand the review to a detached `tagteam background`. False if it couldn't start: review in the foreground.
    `confirm_round` makes it the turn's confirm round (the last word on a blocking cycle, which can't block)."""
    job = state.path("jobs", f"{_session_file(ev).stem}-{uuid.uuid4().hex[:8]}.json")
    try:
        state.write_json(job, {"ev": dataclasses.asdict(ev), "cfg": cfg, "session": s, "artifacts": artifacts,
                               "pinned": [head, _git_activity(s)], "head_ts": head_ts, "rebuttal": rebuttal,
                               "digests": _digests(artifacts),
                               "confirm_round": confirm_round, "mode": mode,
                               "owned": None if owned is None else sorted(owned)})
        _detach([sys.executable, "-m", "tagteam", "background", str(job)], fd)
    except OSError as e:
        state.log("background review not started; reviewing now", error=repr(e))
        job.unlink(missing_ok=True)
        return False
    return True


def background(path, alarm=False):
    """The detached half of a non-blocking turn end. It holds the session lock it was handed for its whole run.
    An advise review spends none of the turn's rounds; a confirm round's was spent when it started. `alarm` ends a run that overstays its deadline: the lock is freed and
    the run shows as interrupted."""
    job = state.read_json(path)
    pathlib.Path(path).unlink(missing_ok=True)
    if not job:
        return
    since = time.time()
    cfg, s, ev = job["cfg"], job["session"], HookEvent(**job["ev"])
    if alarm:
        signal.alarm(int(cfg["review"]["deadline_s"]) + 120)
    confirm_round = job.get("confirm_round")
    action, msg, run_dir, open_issues, owed = review(
        ev, cfg, s, job["artifacts"], confirm_round or 1, "turn", limits.HELD, bool(confirm_round), job["rebuttal"],
        mode=job.get("mode", "advise"), pinned=tuple(job["pinned"]),
        owned=None if job.get("owned") is None else set(job["owned"]))
    if confirm_round and open_issues is not None:  # the last word on the blocking cycle: what's left stays a suggestion
        open_issues = verdict.demote(open_issues)
    verdict_in = open_issues is not None and (run_dir is not None or msg)   # not: no verdict, or already reviewed
    notice = msg if msg and action != "block" and not _has_status_line(ev.agent) and can_notice(ev) else None
    if not can_notice(ev):                           # a blocker blocks instead of a notice
        alert(ev, since)
    covered = (run_dir is not None or open_issues is not None) and not owed   # not stopped, nothing owed: else
    if not (verdict_in or notice or covered or owed):                         # it is left for the next Stop
        return

    def settle(cur):
        if owed:
            _owe(cur, s, owed)
        if covered and cur.get("baseline") == s.get("baseline"):   # even in a later turn that kept this review point
            seen, hold = job.get("digests") or {}, cur.get("hold")   # hold: a later turn's wait timed out
            touched = [p for p in cur.get("touched", []) if not changes.in_repo(p, s.get("repo"))
                       and changes.file_digest(p) != seen.get(p, "unseen")]   # changed again since that Stop
            _advance(cur, job["pinned"][0], job.get("head_ts", s["started"]), job["artifacts"], seen)
            cur["touched"] = touched
            if hold:
                cur["hold"] = True
            if cur.get("round") == 0:
                cur.update(turn_baseline=cur["baseline"], turn_baseline_ts=cur["baseline_ts"])
        if verdict_in:
            _carry(open_issues, msg if action == "block" else None)(cur)   # a blocker blocks the next Stop
        if notice:
            cur["notice"] = notice                   # no status line: shown once, at the next prompt
    _write_back(_session_file(ev), s.get("turn_id"), settle, settle)
    if verdict_in:
        state.log("background review", run=str(run_dir), action=action, author=ev.agent)


def _owed(ev, cfg, s, sf):
    """A background review left a blocker: this Stop blocks with it as round 1, whatever the turn changed."""
    issues = s.get("prior") or []
    run = _run_record(ev, cfg, s, "turn", 1, False, action="block", prior=0, assignments=[],
                      blocking=len(verdict.gated(issues)),
                      suggestions=len(verdict.gated(issues, "advise")))
    live.record_run(run)
    _write_back(sf, s.get("turn_id"), lambda cur: (cur.update(round=1, owed=None), _sent(cur, issues)))
    return {"action": "block", "message": s["owed"]}


def _sent(cur, issues):
    """Every issue a block message carried was sent whole; a demoted one has a new key and goes again."""
    cur["sent"] = sorted(set(cur.get("sent") or []) | {verdict.key(f) for f in issues})


def _reverted(ev, cfg, s, sf, round_no, head, head_ts):
    """The author undid everything it changed this turn: the open issues are gone and no review is spent."""
    run = _run_record(ev, cfg, s, "turn", round_no, False, reason="reverted")
    live.record_run(run)
    _write_back(sf, s.get("turn_id"), lambda cur: (cur.update(      # not a round: a redo hits the blocked digest, which counts
        prior=[], reverted_prior=cur.get("prior") or cur.get("reverted_prior") or []), _advance(cur, head, head_ts, [])))
    state.log("changes reverted; open issues resolved without a review", author=ev.agent, round=round_no)
    return {"action": "allow", "message": completion(run)}


def plan_gate(ev, cfg):
    """Review a plan before the user approves it (Claude ExitPlanMode)."""
    return _session_guard(ev, 0, _plan_gate, ev, cfg, lane=":plan")   # its own lane: a background code review never delays or skips a plan


def _plan_gate(ev, cfg, lock, fd):
    started = _clock()
    if not ev.plan_text.strip():
        return None
    s = state.read_json(_session_file(ev)) or {"prompt": "", "repo": changes.repo_root(ev.cwd), "prior": []}
    art = {"path": "(proposed plan)", "kind": "plan", "status": "added",
           "lines_changed": ev.plan_text.count("\n") + 1, "diff": ev.plan_text}
    if not wanted(ev, cfg, [art]):
        return None
    prior, m = s.get("plan_prior") or [], cfg["limits"]["max_rounds_per_turn"]
    gate_rounds = s.get("plan_rounds", 0) + 1
    confirm = gate_rounds == m + 1 and bool(prior)
    if gate_rounds > m and not confirm:
        return None
    action, msg, run_dir, open_issues, _ = review(ev, cfg, {**s, "prior": prior}, [art], gate_rounds, "plan-gate",
                                                  lock, confirm, started=started)
    verdict_in = open_issues is not None
    if open_issues is None:                          # nobody re-checked it: what was open stays open
        open_issues = prior

    def settle(cur):                                 # findings carry only from a block to the next try at the same plan;
        if verdict_in or action == "block":          # with no verdict the plan's open blocker waits for one
            cur["plan_rounds"], cur["plan_prior"] = (0, []) if action == "allow" else (gate_rounds, open_issues)
    _write_back(_session_file(ev), s.get("turn_id"), settle)
    if run_dir is None and action == "allow" and not open_issues and not msg:
        return None
    return {"action": action, "message": msg}


HANDLERS = {"turn-start": turn_start, "pre": pre, "touch": touch, "turn-end": turn_end, "plan-gate": plan_gate}
