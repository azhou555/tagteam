"""Ownership ledger (Claude, Codex): which tool call changed which file. At Stop it labels each changed file own, foreign or
unattributed, and only own files can block. The whole-tree diff still decides what is reviewed.

core calls every entry point through a guard: a failure is logged and the review goes on as if every change were
the session's own. See docs/attribution-redesign.md.

Session ledger  ledger/<agent>-<sid>.json  {"pending": {call: pending}, "calls": [closed], "tracked": {repo: n},
                                          "slow": {repo: time of its last slow snapshot}, "jobs": [job],
                                          "untrusted": time of the last call that went unrecorded}
  pending  {call, agent_id, tool, t0, repo, kind: files|tree|skipped, pre: {abs path: blob|None} | tree id, snapshot_ms?,
            ended?: when a Stop found no agent running, for a subagent's call}
  closed   {call, agent_id, tool, kind, t0, t1, repo, deltas: {abs path: [pre blob, post blob]}, snapshot_ms?}
  job      {call, agent_id, task, t0, repo: its cwd, ended?}: a command that went on in the background
Repo journal    journal/<sha1(repo)[:16]>.jsonl, one line per closed call that changed something:
  {ts, session, agent_id, call, t0, t1, paths}
"""
import hashlib
import json
import os
import time

from . import changes, harnesses, limits, state
from .adapters import extract_paths

TTL = 86400
JOURNAL_MAX = 1 << 20
SHADOW_MAX = 20 << 20
SHADOW_TTL = 8 * 86400
SLOW_TTL = 300                                       # one slow snapshot is often a busy machine, not a slow repo
FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"}
AUTHORS = {"claude", "codex"}


def _file(ev):
    return state.path("ledger", limits.safe_session_key(ev.agent, ev.session_id) + ".json")


def _update(ev, change):
    """Read-modify-write the session ledger under its lock: parallel subagents share one session."""
    f = _file(ev)
    with state.locked("ledger-" + f.stem):      # not f.stem: that is the session file's lock
        d = state.read_json(f) or {}
        d.setdefault("pending", {})
        d.setdefault("calls", [])
        change(d)
        cutoff = time.time() - TTL
        d["pending"] = {k: v for k, v in d["pending"].items() if v["t0"] >= cutoff}
        d["calls"] = [c for c in d["calls"] if c["t1"] >= cutoff]
        d["jobs"] = [j for j in d.get("jobs", []) if j["t0"] >= cutoff]
        state.write_json(f, d)


def norm(path):
    """Resolve the directories (macOS /var is /private/var), not the file itself: a symlink stays the link."""
    return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))


def _real(paths):
    return [norm(p) for p in paths]


def _journal_key(repo):
    return hashlib.sha1(repo.encode()).hexdigest()[:16]


def _journal(repo):
    return state.path("journal", _journal_key(repo) + ".jsonl")


def _append_pruned(p, lock, rec, limit, ttl=TTL):
    """Many sessions append to p, so the append and the prune share one lock."""
    with state.locked(lock):
        state.append_jsonl(p, rec)
        if p.stat().st_size > limit:
            keep = state.read_jsonl(p, time.time() - ttl)
            tmp = p.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text("".join(json.dumps(r) + "\n" for r in keep))
            os.replace(tmp, p)


def journal_append(repo, rec):
    _append_pruned(_journal(repo), "journal-" + _journal_key(repo), rec, JOURNAL_MAX)


def _sweep_dead_ledgers():
    """A ledger prunes itself only when its session writes: drop the ones no session has touched for a day."""
    cutoff = time.time() - TTL
    for f in state.path("ledger", "x").parent.glob("*.json"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def _tracked(repo, d):
    n = (d.get("tracked") or {}).get(repo)
    return n if n is not None else changes.git(repo, "ls-files", "-z").count("\0")


def _timed_snapshot(repo):
    t = time.monotonic()
    tree = changes.snapshot(repo)
    return tree, (time.monotonic() - t) * 1000


def pre(ev, cfg):
    call = ev.call
    repo = changes.repo_root(ev.cwd)
    rec = {"call": call["id"], "agent_id": call["agent_id"], "tool": call["tool"], "t0": time.time(), "repo": repo}
    tracked = None
    if call["tool"] in FILE_TOOLS:
        rec.update(kind="files", pre=changes.blob_ids(repo, _real(extract_paths(call["input"], ev.cwd))))
    elif not repo:
        return                                       # a Bash call outside any repo: no tree to watch
    else:
        d = state.read_json(_file(ev)) or {}
        tracked = _tracked(repo, d)
        if tracked > cfg["ledger"]["max_tree_files"] or time.time() - (d.get("slow") or {}).get(repo, 0) < SLOW_TTL:
            rec.update(kind="skipped", pre=None)
        else:
            tree, ms = _timed_snapshot(repo)
            rec.update(kind="tree", pre=tree, snapshot_ms=ms)

    def add(d):
        d["pending"][call["id"]] = rec
        if tracked is not None:
            d.setdefault("tracked", {})[repo] = tracked
    _update(ev, add)


def distrust(ev):
    """A call went unrecorded (no Pre hook, or a ledger error): ownership since then can't be vouched for."""
    _update(ev, lambda d: d.update(untrusted=time.time()))


def check_hooks(ev):
    """Distrust the window when the agent skips the hooks that record calls until the user approves them: no call on
    record then says nothing about who wrote. Asked as a turn starts, as a Stop begins, and again in `owners`: that
    stamp is later than the Stop's snapshot, so it also covers the next round, and an approval given in between can't
    vouch for the writes before it."""
    trust = harnesses.get(ev.agent).hook_trust
    if trust and trust(("PreToolUse", "PostToolUse")) in ("unapproved", "stale"):
        distrust(ev)


def post(ev, cfg):
    call_id = ev.call["id"]
    if ev.call["task"]:                              # first, and with no git call: a failure below must not lose it
        job = {"call": call_id, "agent_id": ev.call["agent_id"], "task": ev.call["task"], "t0": time.time(), "repo": ev.cwd}
        _update(ev, lambda d: d.setdefault("jobs", []).append(job))
    p = ((state.read_json(_file(ev)) or {}).get("pending") or {}).get(call_id)
    if not p:                                        # no Pre hook ran: installed mid-call, or hooks older than the package
        distrust(ev)
        return
    repo, deltas, ms, slow = p["repo"], {}, p.get("snapshot_ms"), False
    if p["kind"] == "files":
        now = changes.blob_ids(repo, list(p["pre"]))
        deltas = {path: [b, now[path]] for path, b in p["pre"].items() if now[path] != b}
    elif p["kind"] == "tree":
        tree, post_ms = _timed_snapshot(repo)
        slow = max(ms, post_ms) > cfg["ledger"]["max_snapshot_ms"]   # untracked data the file count can't see
        ms += post_ms
        deltas = {os.path.join(repo, rel): d for rel, d in changes.tree_deltas(repo, p["pre"], tree).items()}
    closed = {k: v for k, v in p.items() if k not in ("pre", "snapshot_ms")}
    closed.update(t1=time.time(), deltas=deltas)
    if ms is not None:
        closed["snapshot_ms"] = round(ms, 1)

    def close(d):
        d["pending"].pop(call_id, None)
        d["calls"].append(closed)
        if p["kind"] == "tree" and slow:
            d.setdefault("slow", {})[repo] = time.time()
    _update(ev, close)
    if repo and deltas:
        journal_append(repo, {"ts": closed["t1"], "session": ev.session_id, "agent_id": closed["agent_id"],
                              "call": call_id, "t0": closed["t0"], "t1": closed["t1"], "paths": sorted(deltas)})


def settle(ev):
    """End what this Stop no longer lists as running. A subagent's command isn't listed by itself, only its agent, and
    dies with it: with no agent left, its jobs and its unfinished calls (an interrupt) are over."""
    d = state.read_json(_file(ev)) or {}
    if ev.running is None or not (d.get("jobs") or d.get("pending")):
        return
    ids, agents = {t["id"] for t in ev.running}, any(t["type"] != "shell" for t in ev.running)

    def end(d):
        for x in d.get("jobs", []) + [p for p in d["pending"].values() if p["agent_id"]]:
            if x.get("task") not in ids and not (x["agent_id"] and agents):
                x.setdefault("ended", time.time())
    _update(ev, end)


def _overlaps(calls):
    """Pairs of calls whose [t0, t1] windows overlap."""
    calls, n = sorted(calls, key=lambda c: c["t0"]), 0
    for i, a in enumerate(calls):
        for b in calls[i + 1:]:
            if b["t0"] >= a["t1"]:
                break
            n += 1
    return n


def _spans(calls, path):
    """[[pre, post]] of this session's calls on `path`, calls overlapping in time merged into one span: parallel
    subagents' before and after readings interleave, so only the span's ends are comparable."""
    spans = []
    for c in sorted((c for c in calls if path in c["deltas"]), key=lambda c: c["t0"]):
        pre, post = c["deltas"][path]
        if spans and c["t0"] < spans[-1][2]:
            if c["t1"] >= spans[-1][2]:
                spans[-1][1:] = [post, c["t1"]]
        else:
            spans.append([pre, post, c["t1"]])
    return [s[:2] for s in spans]


def _chain(spans, base, now):
    """True when the session's spans lead unbroken from `base` to `now`: nobody else wrote in between. A call that
    finished after the last review's snapshot but whose write that snapshot already holds is skipped."""
    while len(spans) > 1 and spans[0][0] != base and spans[0][1] == base:
        spans = spans[1:]
    return bool(spans) and spans[0][0] == base and spans[-1][1] == now and all(
        b[0] == a[1] for a, b in zip(spans, spans[1:]))


def _others(ev, repo, since):
    """Paths another session's calls changed in `repo` since `since`."""
    return {p for r in state.read_jsonl(_journal(repo), since) if r["session"] != ev.session_id for p in r["paths"]}


def _label(calls, path, base, now, others):
    """own, foreign (another session's call changed it too, even inside one of ours) or unattributed."""
    return "foreign" if path in others else "own" if _chain(_spans(calls, path), base, now) else "unattributed"


def _window(ev, since):
    d = state.read_json(_file(ev)) or {}
    return d, [c for c in d.get("calls", []) if c["t1"] >= since]


def unreviewed(ev, repo, since):
    """True when this session's tool calls wrote under `repo` since `since`, or may have: a call too costly to snapshot,
    one still open, or a background job, until a review point passes its end. A main-agent call open since before the
    review point was abandoned: the agent can't stop with one running."""
    d, calls = _window(ev, since)
    cutoff = time.time() - TTL                       # an idle session's ledger isn't pruned until its next write
    maybe = [c for c in calls if c["kind"] == "skipped"] + [
        x for x in [*d.get("jobs", []), *d.get("pending", {}).values()]
        if x["t0"] >= cutoff and x.get("ended", since) >= since and (x["agent_id"] or x.get("task") or x["t0"] >= since)]
    return any(changes.in_repo(p, repo) for c in calls for p in c["deltas"]) or any(
        x["repo"] and changes.in_repo(x["repo"], repo) for x in maybe)


def owners(ev, cfg, s, base, since, head, artifacts):
    """{artifact path: own | foreign | unattributed} for the repo diff `base` -> `head`, or None when the ledger can't
    vouch for this window and every change counts as the session's own, as before the ledger. Logs one shadow.jsonl
    line either way."""
    repo = s.get("repo")
    check_hooks(ev)
    d, calls = _window(ev, since)
    in_repo = [a for a in artifacts if not os.path.isabs(a["path"])]
    blobs = changes.tree_deltas(repo, base, head) if repo and base and head and in_repo else {}
    others = _others(ev, repo, since) if repo else set()
    labels, mine = {}, set()
    for c in calls:
        mine.update(c["deltas"])
    for a in in_repo:
        path = norm(os.path.join(repo, a["path"]))
        b, now = blobs.get(a["path"], [None, None])
        labels[a["path"]] = _label(calls, path, b, now, others)
    skipped = sum(c["kind"] == "skipped" for c in calls)
    trusted = repo and d.get("untrusted", 0) < since     # after a skipped call the labels still hold: what it wrote is unproven
    by = lambda label: sorted(norm(os.path.join(repo, p)) for p, v in labels.items() if v == label)
    today = sorted(norm(os.path.join(repo or "", a["path"])) for a in in_repo)
    _sweep_dead_ledgers()
    _append_pruned(state.path("shadow.jsonl"), "shadow", {
        "ts": time.time(), "session": ev.session_id, "turn_id": s.get("turn_id"), "repo": repo, "today": today,
        "own": by("own"), "foreign": by("foreign"), "unattributed": by("unattributed"),
        "ledger_only": sorted(mine - set(today)),
        "fallback": not trusted,
        "pending_open": sum(v["t0"] >= since for v in d.get("pending", {}).values()),
        "calls": len(calls), "skipped": skipped, "overlaps": _overlaps(calls),
        "bash_snapshot_ms": [c["snapshot_ms"] for c in calls if "snapshot_ms" in c]}, SHADOW_MAX, SHADOW_TTL)
    if not trusted:
        return None
    return {**labels, **{a["path"]: "own" for a in artifacts if os.path.isabs(a["path"])}}


def worktree_artifacts(ev, s, since, ignore):
    """(artifacts, labels) for what this session's calls changed in git worktrees inside its repo, such as an
    `isolation: worktree` subagent's. The repo's own diff skips them as nested repos (F3)."""
    repo = s.get("repo")
    _, calls = _window(ev, since)
    calls = [c for c in calls if c["repo"] and c["repo"] != repo and changes.in_repo(c["repo"], repo)]
    arts, labels = [], {}
    paths = sorted({p for c in calls for p in c["deltas"]})
    now = changes.blob_ids(repo, paths) if paths else {}
    others = set().union(*(_others(ev, wt, since) for wt in {c["repo"] for c in calls}))
    for path in paths:
        spans = _spans(calls, path)
        rel = os.path.relpath(path, repo)
        if spans[0][0] == now[path] or changes.ignored(rel, ignore):
            continue
        lines, diff = changes.blob_diff(repo, rel, spans[0][0], now[path])
        if not lines:                                # binary, or nothing to read
            continue
        arts.append({"path": rel, "status": "added" if spans[0][0] is None else "deleted" if now[path] is None
                     else "modified", "lines_changed": lines, "diff": diff})
        labels[rel] = _label(calls, path, spans[0][0], now[path], others)
    return arts, labels
