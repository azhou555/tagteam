"""Replay past reviews under two rubric versions and compare what each reports.

    python3 scripts/rubric_eval.py extract OUT [--agent codex] [--select major|guards] [--n 10]
    python3 scripts/rubric_eval.py run OUT [--old HEAD] [--reps 1]   # re-run each case, old and new rubric
    python3 scripts/rubric_eval.py report OUT                        # OUT/report.md; labels from OUT/labels.md

`extract` takes the prompt each reviewer saw from the run's `<agent>-*/prompt.txt`. `--select major` picks runs
whose recorded review raised major+ findings; `--select guards` picks code reviews whose diff adds guard-like lines
(try/except, None checks, fallbacks, retries). Each case is re-run in a worktree of the review-time snapshot when
git still has it, else of HEAD; every variant gets the same tree. `run` spends 2 x reps reviews per case and is
resumable: OUT/manifest.json pins the variants, cases, reviewer options and rubric text, and a resume that changes
them stops. A resume also needs an explicit reviewer `model`, since an empty one
leaves it to the CLI's default. One invocation per OUT at a time (OUT/.lock). Only reads ~/.tagteam; never writes tagteam's state.
"""
import argparse
import concurrent.futures as cf
import contextlib
import difflib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import statistics
import subprocess
import sys
import time
import tomllib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from tagteam import changes, config, core, harnesses, runner, sandbox, state, verdict  # noqa: E402

RUNS = state.HOME / "state" / "runs"
HEADER = re.compile(r"You are (\w+), reviewing work that another AI coding agent \((\w+)\)")
BODY_STARTS = ("The user's request this turn:\n", "## Git activity this turn\n", "\n## Review task: ")
OUTPUT_START = "Respond with ONLY a JSON object"
SANDBOX = re.compile(r"you may read any file under (.+?) for context\.?$", re.M)
GUARD = re.compile(r"^\+(?!\+\+).*(\bexcept\b|\btry:|\bis None\b|\bfallback\b|\bretry\b|\bretries\b|\?\?|\|\| |"
                   r"\bor \[\]|\bor \{\}|\bif not \w|\.get\(|catch\s*\(|return None|\bguard)", re.M)
SECTION = re.compile(r"^### (.+?) \((?:added|modified|deleted|renamed)[^)]*lines changed\)$", re.M)
RANK = verdict.RANK
UPSTREAM = re.compile(r"upstream|root cause|first produced|masks|papers? over|hides the|symptom|at the source", re.I)
DEADLINE = 600


def _recorded(workdir):
    """The recorded findings, or None when the review is missing or failed (its result is null)."""
    result = json.load(open(workdir / "result.json")).get("result") if os.path.exists(workdir / "result.json") else None
    return None if result is None else result.get("findings") or []


def extract(out, n, agent, select):
    cases = []
    for req_path in sorted(RUNS.glob("*/request.json"), reverse=True):
        req = json.load(open(req_path))
        repo = req.get("repo")
        if not repo or repo.startswith("/private/") or not os.path.isdir(repo):
            continue
        for workdir in sorted(req_path.parent.glob(f"{agent}-*")):
            found = _recorded(workdir)
            if found is None or not (workdir / "prompt.txt").exists():
                continue
            prompt = (workdir / "prompt.txt").read_text()
            if select == "major" and not any(RANK[f["severity"]] <= RANK["major"] for f in found):
                continue
            if select == "guards" and ("\n## Review task: code" not in prompt or len(GUARD.findall(prompt)) < 5):
                continue
            root = SANDBOX.search(prompt)
            if not root:
                print(f"skipped {workdir}: no checkout path in its prompt", file=sys.stderr)
                continue
            core._unsandbox({"findings": found}, root.group(1))    # saved before tagteam did this
            cases.append({"run_id": req["run_id"], "agent": agent, "repo": repo, "intent": req.get("intent", ""),
                          "round": req["round"], "sandbox": root.group(1), "prompt": prompt,
                          "recorded": found})
            break
        if len(cases) == n:
            break
    if (out / "manifest.json").exists() or _replayed(out):
        sys.exit(f"{out} already holds replay results; extract into a fresh OUT")
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "cases.jsonl", "w") as f:
        for c in cases:
            f.write(json.dumps(c) + "\n")
    print(f"{len(cases)} cases -> {out / 'cases.jsonl'}")


def _rubric(rev):
    if rev == "WORKING":
        return runner.RUBRICS
    text = subprocess.run(["git", "show", f"{rev}:tagteam/data/rubrics.toml"], capture_output=True, text=True,
                          check=True, cwd=pathlib.Path(__file__).resolve().parent.parent).stdout
    return tomllib.loads(text)


def rewrite(prompt, rubric, old_root, new_root):
    """The same review prompt with `rubric`'s preamble, kind, lens and output text, rooted at new_root."""
    reviewer, author = HEADER.match(prompt).groups()
    i = min(k for k in (prompt.find(m) for m in BODY_STARTS) if k >= 0)
    j = prompt.rfind(OUTPUT_START)
    lines = prompt[i:j].split("\n")
    for n, line in enumerate(lines):
        for v in list(rubric["kind"].values()) + list(rubric["lens"].values()):
            head = v.split(":")[0] if not v.startswith("Your lens") else v.split(".")[0]
            if line != v and line.startswith(head + (":" if not v.startswith("Your lens") else ".")):
                lines[n] = v
    body = "\n".join(lines)
    for root in {old_root, old_root.removeprefix("/private")}:
        body = core.swap_root(body, root, new_root)
    return rubric["preamble"].format(reviewer=reviewer, author=author, repo=new_root) + "\n" + body + rubric["output"]


def _snapshot_commit(case):
    """The review-time snapshot commit if git still has it (unreachable `tagteam-review` commits), else None."""
    best, score = None, 0.0
    for c, s in snapshot_scores(case):
        if s > score:
            best, score = c, s
    return best if score >= 0.95 else None


def snapshot_scores(case):
    """[(unreachable `tagteam-review` commit, share of the prompt's added lines it holds)], in fsck order."""
    repo = case["repo"]
    fsck = changes.git(repo, "fsck", "--unreachable", "--no-reflogs", check=False)
    shas = [l.split()[2] for l in fsck.splitlines() if l.startswith("unreachable commit")]
    cands = [s for s in shas if changes.git(repo, "log", "-1", "--format=%s", s, check=False).strip() == "tagteam-review"]
    added = {}
    for m in SECTION.finditer(case["prompt"]):
        rel = m.group(1)
        if rel.startswith(("~", "/")):
            continue
        nxt = SECTION.search(case["prompt"], m.end())
        chunk = case["prompt"][m.end(): nxt.start() if nxt else len(case["prompt"])]
        added[rel] = [l[1:].strip() for l in chunk.split("\n") if l.startswith("+") and not l.startswith("+++")
                      and len(l.strip()) > 8]
    out = []
    for c in cands:
        hit = total = 0
        for rel, want in added.items():
            text = changes.git(repo, "show", f"{c}:{rel}", check=False)
            hit += sum(w in text for w in want)
            total += len(want)
        out.append((c, hit / total if total else 0))
    return out


def _run_variant(case_dir, case, variant, rubric, cwd, opts):
    vdir = case_dir / variant
    if (vdir / "result.json").exists():
        return
    vdir.mkdir(parents=True, exist_ok=True)
    prompt = rewrite(case["prompt"], rubric, case["sandbox"], cwd)
    (vdir / "prompt.txt").write_text(prompt)
    rv = harnesses.get(case["agent"]).reviewer
    argv, stdin, out_file = rv.argv(prompt, opts[case["agent"]], str(vdir), DEADLINE, cwd)
    t0 = time.time()
    stdout, stderr, rc, timed_out = runner._spawn(argv, stdin, cwd, DEADLINE)
    result = None if timed_out else rv.parse(stdout, out_file)
    if result:
        core._unsandbox(result, cwd)      # repo-relative paths, as the recorded findings have, so matching compares files
    state.write_json(vdir / "result.json", {"result": result, "rc": rc, "timed_out": timed_out,
                                            "duration": round(time.time() - t0, 1),
                                            "stdout_tail": (stdout or "")[-4000:], "stderr_tail": (stderr or "")[-2000:]})
    print(f"{case['run_id']} {variant}: {'ok' if result else 'FAILED'} in {time.time() - t0:.0f}s", flush=True)


def _run_case(out, case, rubrics, opts):
    """rubrics: {variant name: rubric}, every variant reviewed on the same tree."""
    case_dir = out / case["run_id"]
    case_dir.mkdir(exist_ok=True)
    if all((case_dir / v / "result.json").exists() for v in rubrics):
        return
    pinned = case_dir / "tree.json"      # a resumed case reviews the tree its finished variants saw, not today's HEAD
    if pinned.exists():
        tree = json.loads(pinned.read_text())["tree"]
    else:
        commit = _snapshot_commit(case)
        tree = changes.git(case["repo"], "rev-parse", f"{commit or 'HEAD'}^{{tree}}").strip()
        state.write_json(pinned, {"snapshot": bool(commit), "tree": tree})
    with sandbox.checkout(case["repo"], tree) as cwd:
        if cwd == os.getcwd() or cwd == case["repo"]:
            raise RuntimeError(f"no sandbox for {case['run_id']}; refusing to review in place")
        with cf.ThreadPoolExecutor(len(rubrics)) as ex:
            list(ex.map(lambda kv: _run_variant(case_dir, case, kv[0], kv[1], cwd, opts), rubrics.items()))


def _variants(reps):
    return [f"{v}-{i}" if reps > 1 else v for v in ("old", "new") for i in range(1, reps + 1)]


def _cases(out):
    """(cases, digest of the bytes they were parsed from), checked against the digest its manifest pinned (if one is pinned yet)."""
    raw = (out / "cases.jsonl").read_bytes()
    m = out / "manifest.json"
    pinned = json.loads(m.read_text()).get("cases") if m.exists() else None
    if pinned and pinned != hashlib.sha256(raw).hexdigest():
        sys.exit(f"{out / 'cases.jsonl'} changed since the experiment was pinned")
    return [json.loads(l) for l in raw.decode().splitlines()], hashlib.sha256(raw).hexdigest()


@contextlib.contextmanager
def _exclusive(out):
    """One invocation per OUT at a time, from reading its inputs to writing its last result."""
    out.mkdir(parents=True, exist_ok=True)
    with open(out / ".lock", "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(f"another rubric_eval is using {out}")
        yield


def _replayed(out):
    """Any per-case replay artifact: a result, or the tree a case was pinned to before its first result."""
    return any(out.glob("*/*/result.json")) or any(out.glob("*/tree.json"))


def _pin(out, manifest):
    """The experiment's inputs, fixed by its first run: a resume with other variants, cases, or rubric text would mix
    results from two experiments under one name, so it stops instead."""
    p = out / "manifest.json"
    if not p.exists() and _replayed(out):
        sys.exit(f"{out} holds results with no manifest, so their inputs are unknown; use a fresh OUT")
    if p.exists() and any(not o.get("model") for o in manifest["reviewers"].values()):
        sys.exit(f"{p}: resuming needs a pinned reviewer model, and an empty `model` leaves it to the CLI's default, "
                 "which may have changed; set reviewers.<agent>.model or use a fresh OUT")
    if p.exists() and json.loads(p.read_text()) != manifest:
        sys.exit(f"{p} was written with other variants, cases, reviewer options, or rubrics; use a fresh OUT for a new experiment")
    state.write_json(p, manifest)


def run(out, old, jobs, reps):
    cases, digest = _cases(out)
    by_name = {"old": _rubric(old), "new": _rubric("WORKING")}
    rubrics = {v: by_name[v.split("-")[0]] for v in _variants(reps)}
    opts = {a: config.load()["reviewers"].get(a, {}) for a in sorted({c["agent"] for c in cases})}
    _pin(out, {"variants": list(rubrics), "cases": digest, "reviewers": opts,      # reviewer model and options too
               "rubrics": {k: hashlib.sha256(json.dumps(r, sort_keys=True).encode()).hexdigest() for k, r in by_name.items()}})
    with cf.ThreadPoolExecutor(jobs) as ex:
        for f in cf.as_completed([ex.submit(_run_case, out, c, rubrics, opts) for c in cases]):
            if f.exception():
                print("case failed:", repr(f.exception()), flush=True)


def _labels(out):
    """{finding key: 'real'|'noise'} from labels.md lines `- [real] <key> ...` / `- [noise] <key> ...`."""
    p = out / "labels.md"
    if not p.exists():
        return {}
    return {m.group(2): m.group(1) for m in re.finditer(r"^- \[(real|noise)\] (\S+)", p.read_text(), re.M)}


def _key(case, i):
    return f"{case['run_id']}#{i}"


def _refound(f, findings):
    """Loose: the same file and a nearby line, or a similar claim. Reruns rephrase, so this is approximate."""
    for g in findings:
        if g["file"] == f["file"] and (abs((g["line"] or 0) - (f["line"] or 0)) <= 8 or
                                       difflib.SequenceMatcher(None, g["claim"].lower(), f["claim"].lower()).ratio() > 0.45):
            return g
    return None


def _same_defect(f, findings):
    """Stricter than _refound: the same file and a similar claim. A nearby line alone isn't enough to call a finding
    a repeat, so a distinct bug next to a recorded one still reaches the labeling queue."""
    return any(g["file"] == f["file"] and
               difflib.SequenceMatcher(None, g["claim"].lower(), f["claim"].lower()).ratio() > 0.45 for g in findings)


def _row(f):
    loc = f"{f['file']}:{f['line']}" if f.get("line") else f["file"]
    return f"| {f['severity']} | {f['confidence']:.2f} | `{loc}` | {f['claim'][:160].replace('|', '/')} |"


def report(out):
    cfg = config.load()
    cases, _ = _cases(out)
    labels = _labels(out)
    ran = json.loads((out / "manifest.json").read_text())["variants"]
    names = ["recorded"] + ran
    stats = {v: {"blocks": 0, "sev": {k: 0 for k in RANK}, "conf": [], "failed": 0, "real": 0, "noise": 0,
                 "added": 0, "upstream": 0, "added_real": 0, "added_noise": 0} for v in names}
    lines, label_lines = ["# Rubric replay", ""], ["# Label each recorded finding: replace `[ ]` with `[real]` or "
                                                   "`[noise]`", ""]
    for case in cases:
        d = out / case["run_id"]
        tree = json.loads((d / "tree.json").read_text()) if (d / "tree.json").exists() else {}
        res = {"recorded": case["recorded"]}
        for v in ran:
            r = json.load(open(d / v / "result.json")) if (d / v / "result.json").exists() else {}
            res[v] = (r.get("result") or {}).get("findings") if r.get("result") else None
        lines += [f"## {case['run_id']} · {case['repo']}",
                  f"Request: {case['intent'][:200]!r} · round {case['round']} · tree: "
                  f"{'matched tagteam-review snapshot' if tree.get('snapshot') else 'HEAD (snapshot gone)'}", ""]
        for v, fs in res.items():
            s = stats[v]
            if fs is None:
                s["failed"] += 1
                lines += [f"**{v}**: no result", ""]
                continue
            action, _, _ = verdict.decide({case["agent"]: {"findings": [dict(f) for f in fs]}}, cfg, 1)
            s["blocks"] += action == "block"
            for f in fs:
                s["sev"][f["severity"]] += 1
                s["conf"].append(f["confidence"])
            lines += [f"**{v}**: {action}, {len(fs)} findings", "", "| sev | conf | where | claim |", "|---|---|---|---|"]
            lines += [_row(f) for f in fs] + [""]
        for i, f in enumerate(case["recorded"]):
            k = _key(case, i)
            if RANK[f["severity"]] > RANK["major"]:
                continue
            label_lines.append(f"- [{labels.get(k, ' ')}] {k} [{f['severity']}] `{f['file']}:{f['line']}` {f['claim']}"
                               + (f"\n  Evidence: {f['evidence'][:300]}" if f.get("evidence") else ""))
            for v in ran:
                g = res[v] and _refound(f, res[v])
                if g and RANK[g["severity"]] <= RANK["major"] and k in labels:
                    stats[v][labels[k]] += 1
            if k in labels:
                stats["recorded"][labels[k]] += 1
        for v in ran:      # major+ findings the recorded review didn't raise: the rubric's possible gains, or noise
            for j, f in enumerate(res[v] or []):
                if RANK[f["severity"]] > RANK["major"] or _same_defect(f, case["recorded"]):
                    continue
                k, up = f"{case['run_id']}/{v}#{j}", bool(UPSTREAM.search(" ".join(
                    str(f.get(x) or "") for x in ("claim", "evidence", "suggested_fix"))))
                stats[v]["added"] += 1
                stats[v]["upstream"] += up
                if k in labels:
                    stats[v]["added_" + labels[k]] += 1
                label_lines.append(f"- [{labels.get(k, ' ')}] {k} (added{', upstream' if up else ''}) [{f['severity']}] "
                                   f"`{f['file']}:{f['line']}` {f['claim']}"
                                   + (f"\n  Evidence: {f['evidence'][:300]}" if f.get("evidence") else ""))
    head = ["| | " + " | ".join(names) + " |", "|---" * (len(names) + 1) + "|"]
    for name, fn in [("would block", lambda s: s["blocks"]), ("no result", lambda s: s["failed"]),
                     *[(sev, lambda s, sev=sev: s["sev"][sev]) for sev in RANK],
                     ("median confidence", lambda s: f"{statistics.median(s['conf']):.2f}" if s["conf"] else "-"),
                     ("confidence < 0.6", lambda s: sum(c < 0.6 for c in s["conf"])),
                     ("labeled real, kept at major+", lambda s: s["real"]),
                     ("labeled noise, kept at major+", lambda s: s["noise"]),
                     ("added major+ (not recorded)", lambda s: s["added"]),
                     ("added, upstream wording (candidate)", lambda s: s["upstream"]),
                     ("added, labeled real", lambda s: s["added_real"]),
                     ("added, labeled noise", lambda s: s["added_noise"])]:
        head.append(f"| {name} | " + " | ".join(str(fn(stats[v])) for v in names) + " |")
    (out / "report.md").write_text("\n".join(lines[:2] + [f"{len(cases)} cases", ""] + head + [""] + lines[2:]))
    (out / "labels.md").write_text("\n".join(label_lines) + "\n")     # rebuilt each time; labels so far carry over
    print("\n".join(head))
    print(f"\n{out / 'report.md'}" + ("" if labels else f"\nunlabeled: fill in {out / 'labels.md'}, then report again"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["extract", "run", "report"])
    ap.add_argument("out", type=pathlib.Path)
    ap.add_argument("--n", type=int, default=10)
    ap.add_argument("--agent", default="codex", help="whose saved reviews to replay")
    ap.add_argument("--select", choices=["major", "guards"], default="major")
    ap.add_argument("--reps", type=int, default=1, help="reviews per rubric version per case")
    ap.add_argument("--old", default="HEAD", help="git rev of the old rubrics.toml (default HEAD)")
    ap.add_argument("--jobs", type=int, default=3)
    a = ap.parse_args()
    a.out = a.out.resolve()      # reviewers run from a temp checkout and write their output under OUT
    with _exclusive(a.out):
        {"extract": lambda: extract(a.out, a.n, a.agent, a.select), "run": lambda: run(a.out, a.old, a.jobs, a.reps),
         "report": lambda: report(a.out)}[a.cmd]()


if __name__ == "__main__":
    main()
