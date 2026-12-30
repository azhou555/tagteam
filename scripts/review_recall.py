"""Measure how many real bugs tagteam's reviews catch: replay the commit that introduced each later-fixed bug.

    python3 scripts/review_recall.py mine OUT                     # OUT/cases.json, OUT/skipped.json
    python3 scripts/review_recall.py run OUT --variant A --reps 3 --agent codex [--limit 5]
    python3 scripts/review_recall.py score OUT                    # OUT/report.md

`mine` takes each `fix` commit, blames (-w -M) the code lines it removed or changed on its parent, and keeps the
fix when one commit introduced most of those lines. The ground truth is the fix's hunks in that commit's own
coordinates, plus the fix's diff and message.

`run` reviews each introducing commit's diff through tagteam's runner, in a sandbox of that commit's tree taken
from a scratch repo that holds only the commit and its ancestors (the later fix stays out of reach). Variants:
A = the request tagteam sends today (the saved turn prompt when one covers this diff, else the commit message);
B = A plus the 5 earlier commit messages and the full text of the docs/*.md or tasks/*.md files the diff touches
or the message names; C = the diff alone. Results land in OUT/<case>/<variant>-<agent>-<rep>/result.json; the
manifest, lock and resume rules are rubric_eval's. tagteam's own state goes to OUT/home, never ~/.tagteam.

`score` treats a finding as a candidate catch when its file matches a ground-truth hunk and its line is within 5
lines of it, then asks a judge from the other vendor whether the finding names the defect the fix repaired.
"""
import argparse
import os
import pathlib
import sys


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["mine", "run", "score"])
    ap.add_argument("out", type=pathlib.Path)
    ap.add_argument("--variant", choices=["A", "B", "C"], default="A")
    ap.add_argument("--reps", type=int, default=1)
    ap.add_argument("--agent", choices=["claude", "codex"], default="codex")
    ap.add_argument("--limit", type=int, help="only the first N cases")
    ap.add_argument("--jobs", type=int, default=4)
    return ap.parse_args(argv)


if __name__ == "__main__":   # before tagteam is imported: state.HOME is read once, at import
    os.environ["TAGTEAM_HOME"] = str(parse_args().out.resolve() / "home")

import collections  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402

import concurrent.futures as cf  # noqa: E402
import inspect  # noqa: E402
import shutil  # noqa: E402
import statistics  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
from tagteam import changes, classify, config, core, router, runner, sandbox, state  # noqa: E402
from tagteam.harnesses import base  # noqa: E402
import rubric_eval  # noqa: E402  (its OUT lock and manifest pinning)

REAL_RUNS = pathlib.Path.home() / ".tagteam" / "state" / "runs"     # read only
NOT_CODE = re.compile(r"^(tests|docs|tasks)/|\.md$")
TRAILER = re.compile(r"^(Claude-Session|Co-Authored-By|Signed-off-by|Generated-By):.*$|^https://claude\.ai/\S*$",
                     re.M | re.I)
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.M)
CLEAR = 0.6            # the introducing commit's share of the blamed lines
MERGE_GAP = 3          # blamed lines this close form one hunk


def git(*args, check=True):
    return changes.git(ROOT, *args, check=check)


MAIN_CHECKOUT = os.path.dirname(os.path.realpath(os.path.join(ROOT, git("rev-parse", "--git-common-dir").strip())))


def message(sha):
    text = TRAILER.sub("", git("log", "-1", "--format=%B", sha))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def removed_lines(fix):
    """{path at the fix's parent: [line numbers]} of the code lines the fix removed or changed."""
    out = {}
    for path in git("diff", "--name-only", "--no-renames", f"{fix}^", fix).split():
        if NOT_CODE.search(path):
            continue
        for m in HUNK.finditer(git("diff", "-U0", "--no-renames", f"{fix}^", fix, "--", path)):
            start, n = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            if n:                # an insertion removes no line, and `git blame` with no range blames the whole file
                out.setdefault(path, []).extend(range(start, start + n))
    return out


def blame(rev, path, lines):
    """[(commit, path in that commit, line in that commit)] for each line of `path` at `rev`."""
    out, ranges = [], []
    for n in sorted(lines):
        if ranges and n == ranges[-1][1] + 1:
            ranges[-1][1] = n
        else:
            ranges.append([n, n])
    args = [a for r in ranges for a in ("-L", f"{r[0]},{r[1]}")]
    sha = orig = None
    for line in git("blame", "-w", "-M", "-C", "--line-porcelain", *args, rev, "--", path).splitlines():
        if re.match(r"^[0-9a-f]{40} \d+ \d+", line):
            sha, orig = line.split()[0], int(line.split()[1])
        elif line.startswith("filename "):
            out.append((sha, line[9:], orig))
    return out


def hunks(lines):
    """[{file, start, end}] from (file, line) pairs, nearby lines merged."""
    out = []
    for f, n in sorted(set(lines)):
        if out and out[-1]["file"] == f and n - out[-1]["end"] <= MERGE_GAP:
            out[-1]["end"] = n
        else:
            out.append({"file": f, "start": n, "end": n})
    return out


def saved_request(intro):
    """(intent, run id) of a saved tagteam review whose prompt shows nearly all of `intro`'s added code lines."""
    added = [l[1:].strip() for l in git("diff", "--no-renames", f"{intro}^", intro, "--", ".", ":!tests",
                                         ":!docs", ":!tasks").splitlines()
             if l.startswith("+") and not l.startswith("+++") and len(l.strip()) > 8]
    if not added:
        return None
    for req in sorted(REAL_RUNS.glob("*/request.json")):
        try:
            r = json.loads(req.read_text())
        except (OSError, ValueError):
            continue
        if os.path.realpath(r.get("repo") or "") != MAIN_CHECKOUT:
            continue
        for p in req.parent.glob("*/prompt.txt"):
            text = p.read_text()
            if sum(a in text for a in added) / len(added) >= 0.95:
                return r.get("intent") or "", r["run_id"]
    return None


def mine(out):
    if (out / "manifest.json").exists():
        sys.exit(f"{out} already holds replay results; mine into a fresh OUT")
    roots =set(git("rev-list", "--max-parents=0", "HEAD").split())
    fixes = [l.split(" ", 1) for l in git("log", "--no-merges", "--format=%H %s", "HEAD").splitlines()
             if re.match(r"^[0-9a-f]+ fix\b", l)]
    cases, skipped = [], []
    for fix, subject in fixes:
        gone = removed_lines(fix)
        if not gone:
            skipped.append({"fix": fix[:7], "subject": subject, "why": "pure addition: no code line removed or changed"})
            continue
        blamed = [b for path, lines in gone.items() for b in blame(f"{fix}^", path, lines)]
        counts = collections.Counter(b[0] for b in blamed)
        intro, n = counts.most_common(1)[0]
        share = n / len(blamed)
        why = ("introduced by the root commit" if intro in roots else
               f"no clear introducing commit (top {intro[:7]} has {share:.0%})" if share < CLEAR else None)
        diff = git("diff", "--no-renames", f"{intro}^", intro) if not why else ""
        if not why and not any(not NOT_CODE.search(p) for p in git("diff", "--name-only", f"{intro}^", intro).split()):
            why = "introducing commit has no code diff"
        if why:
            skipped.append({"fix": fix[:7], "subject": subject, "why": why,
                            "blame": {k[:7]: v for k, v in counts.most_common()}})
            continue
        saved = saved_request(intro)
        fix_diff = git("diff", "--no-renames", f"{fix}^", fix, "--", ".", ":!docs", ":!tasks")
        cases.append({"id": fix[:7], "fix": fix, "fix_message": message(fix), "fix_diff": fix_diff,
                      "intro": intro, "intro_subject": git("log", "-1", "--format=%s", intro).strip(),
                      "request": saved[0] if saved else message(intro),
                      "request_source": f"saved prompt {saved[1]}" if saved else "commit message",
                      "truth": hunks((f, ln) for c, f, ln in blamed if c == intro),
                      "blame": {k[:7]: v for k, v in counts.most_common()}, "intro_diff_chars": len(diff)})
    out.mkdir(parents=True, exist_ok=True)
    (out / "cases.json").write_text(json.dumps(cases, indent=1))
    (out / "skipped.json").write_text(json.dumps(skipped, indent=1))
    print(f"{len(cases)} cases, {len(skipped)} skipped -> {out / 'cases.json'}")
    for c in cases:
        print(f"  {c['id']} <- {c['intro'][:7]} {c['intro_diff_chars']:>7} chars  {c['request_source']:<28} "
              f"{c['intro_subject'][:60]}")
    for s in skipped:
        print(f"  skip {s['fix']}: {s['why']}")


MODELS = {"codex": "gpt-6.2-sol", "claude": "claude-opus-5-5"}     # each CLI's default today, pinned
OTHER = {"codex": "claude", "claude": "codex"}      # the author label a reviewer sees, and the vendor that judges it
DEADLINE = 600         # production gives 240s with setup; report durations instead of losing slow reviews
WINDOW = 5
DECISION_REPS = (1, 2, 3)     # the rule compares exactly these reps of A and B on codex; extra reps only add rows
QUOTA_STOP = 3         # consecutive quota failures that stop a run (resume it later)
BANNED = re.compile(r"\b(eval\w*|benchmark\w*|test[- ]?cases?|judg\w*|rubric\w*|experiment\w*|scor\w+|recall)\b", re.I)
DOC_PATH = re.compile(r"^(docs|tasks)/.+\.md$")
DOC_NAMED = re.compile(r"\b(?:docs|tasks)/[\w./-]+\.md\b")
HISTORY_HEAD = "## Background\nEarlier commits on this branch, newest first:\n"
DOCS_HEAD = "\n\nProject notes this change touches or mentions, as they stand with this change:\n"
assert not any(BANNED.search(t) for t in (HISTORY_HEAD, DOCS_HEAD))


def scratch_repo(out, intro):
    """A bare repo holding `intro` and its ancestors only, so no later commit (the fix) is in a reviewer's reach."""
    repo = out / "repos" / f"{intro[:7]}.git"
    if not (repo / "HEAD").exists():
        tmp = repo.with_name(repo.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True)
        changes.git(tmp, "init", "-q", "--bare")
        changes.git(tmp, "fetch", "-q", "--no-tags", str(ROOT), f"{intro}:refs/heads/main")
        changes.git(tmp, "symbolic-ref", "HEAD", "refs/heads/main")
        if set(changes.git(tmp, "rev-list", "--all").split()) != set(git("rev-list", intro).split()):
            raise RuntimeError(f"{tmp} holds commits that aren't {intro[:7]} or its ancestors")
        tmp.rename(repo)
    return repo


def background(case, repo):
    """Variant B's addition: the 5 earlier commit messages and the docs/tasks notes the change touches or names."""
    intro = case["intro"]
    shas = changes.git(repo, "rev-list", "--first-parent", "-5", f"{intro}^").split()
    text = HISTORY_HEAD + "\n".join("- " + message(s).replace("\n", "\n  ") for s in shas)
    touched = [p for p in changes.git(repo, "diff", "--name-only", f"{intro}^", intro).split() if DOC_PATH.match(p)]
    notes = [(p, changes.git(repo, "show", f"{intro}:{p}", check=False))
             for p in dict.fromkeys(touched + DOC_NAMED.findall(message(intro)))]
    notes = [(p, t) for p, t in notes if t]
    return text + (DOCS_HEAD + "".join(f"\n### {p}\n{t}" for p, t in notes) if notes else "")


def prompt_for(case, variant, agent, cwd, cfg, repo):
    """The prompt tagteam would send a lone reviewer (`run` lists only `agent`) for this commit's diff."""
    intro = case["intro"]
    groups = {}
    for a in classify.annotate(changes.diff_trees(repo, f"{intro}^", intro, cfg["review"]["ignore"]), cfg):
        groups.setdefault(a["kind"], []).append(a)
    tasks = router._assign(OTHER[agent], groups, cfg, lambda kind, n: [agent], ())[agent]
    text = runner.build_prompt(agent, OTHER[agent], cwd, "" if variant == "C" else case["request"], tasks,
                               cfg["review"]["max_diff_chars"])
    if variant == "B":
        i = text.index("\n## Review task: ")
        text = text[:i] + "\n" + background(case, repo) + text[i:]
    return text


def _cases(out, limit=None):
    raw = (out / "cases.json").read_bytes()
    cases = json.loads(raw)
    return cases[:limit] if limit else cases, hashlib.sha256(raw).hexdigest()


PROMPT_CODE = (runner, router, classify, changes)       # with this script, all that builds a prompt: whole files, helpers included


def _manifest(digest, cfg):
    """The inputs every arm shares; a resume that changes any of them stops (rubric_eval._pin)."""
    code = "".join(map(inspect.getsource, (sys.modules[__name__], *PROMPT_CODE)))
    return {"cases": digest, "reviewers": {a: {"model": m} for a, m in MODELS.items()}, "deadline_s": DEADLINE,
            "settings": {k: cfg[k] for k in ("review", "classify")},     # ignore rules, checks per change, diff budget
            "rubrics": hashlib.sha256(json.dumps(runner.RUBRICS, sort_keys=True).encode()).hexdigest(),
            "prompts": hashlib.sha256(code.encode()).hexdigest()}


def _unpinned(out, digest, cases):
    """Why OUT's results can't settle the decision rule: their cases, settings or prompts aren't the pinned ones. None
    if fine."""
    m = state.read_json(out / "manifest.json") or {}

    def strays(intro):
        pins = (state.read_json(out / intro[:7] / "tree.json") or {}).get("prompts") or {}
        saved = {(arm, r): state.read_json(out / intro[:7] / f"{arm}-{r}" / "result.json")
                 for arm in ("A-codex", "B-codex") for r in DECISION_REPS}
        return any(s and (not s.get("prompt") or s["prompt"] != pins.get(arm)) for (arm, _), s in saved.items())
    return ("OUT has no manifest that pins the review settings" if not m.get("settings") else
            "cases.json changed after the replay" if m.get("cases") != digest else
            "a review's prompt was not checked against its pin" if any(strays(c["intro"]) for c in cases) else None)


def _prompt_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def review(out, case, slot, cfg, repo, tree, pinned, quota_run):
    variant, agent, _ = slot.split("-")
    d = out / case["intro"][:7] / slot
    done = state.read_json(d / "result.json")          # a quota failure is no answer: a rerun tries that slot again
    if (done and not done["meta"].get("quota_error")) or quota_run["stop"]:
        return
    d.mkdir(parents=True, exist_ok=True)
    with sandbox.checkout(str(repo), tree) as cwd:
        if not os.path.basename(cwd).startswith(sandbox.PREFIX):
            raise RuntimeError(f"no sandbox for {slot}; refusing to review in place")
        prompt = prompt_for(case, variant, agent, cwd, cfg, repo)
        if _prompt_hash(prompt.replace(cwd, "CHECKOUT")) != pinned:
            raise RuntimeError(f"{case['intro'][:7]} {slot}: the prompt changed after it was pinned")
        rec, result = runner.run_one(agent, cfg, prompt, cwd, DEADLINE, str(d))
        wrote = sandbox.dirty(cwd, tree)
        if result:
            core._unsandbox(result, cwd)
    work = max(d.glob(f"{agent}-*"), key=os.path.getmtime)
    state.write_json(d / "result.json", {"meta": rec, "result": result, "reads": state.read_json(work / "reads.json"),
                                         "wrote": wrote, "work": work.name, "prompt": pinned})
    with quota_run["lock"]:
        quota_run["streak"] = quota_run["streak"] + 1 if rec.get("quota_error") else 0
        if quota_run["streak"] >= QUOTA_STOP:
            quota_run["stop"] = True
    n = len(result["findings"]) if result else None
    print(f"{case['intro'][:7]} {slot}: {'%d findings' % n if result else 'FAILED ' + rec.get('error', '')[:120]} "
          f"in {rec['duration']}s", flush=True)


def run(out, variant, reps, agent, limit, jobs):
    cases, digest = _cases(out, limit)
    cfg = config.load()
    rubric_eval._pin(out, _manifest(digest, cfg))
    cfg["reviewers"].update({"use": [agent], agent: {"model": MODELS[agent]}})
    intros = list({c["intro"]: c for c in reversed(cases)}.values())[::-1]     # cases sharing a commit share reviews
    trees = {}
    for c in intros:
        repo = scratch_repo(out, c["intro"])
        tree = changes.git(repo, "rev-parse", f"{c['intro']}^{{tree}}").strip()
        # The code fingerprint can't see what git's own settings do to a diff, so every arm's prompt is pinned too.
        p = out / c["intro"][:7] / "tree.json"
        pinned = (state.read_json(p) or {}).get("prompts") or {}
        prompts = {f"{v}-{agent}": _prompt_hash(prompt_for(c, v, agent, "CHECKOUT", cfg, repo)) for v in "ABC"}
        if any(pinned.get(k, h) != h for k, h in prompts.items()):
            sys.exit(f"{c['intro'][:7]}'s prompts differ from the ones this experiment began with; use a fresh OUT")
        state.write_json(p, {"intro": c["intro"], "tree": tree, "prompts": {**pinned, **prompts}})
        trees[c["intro"]] = (repo, tree, prompts[f"{variant}-{agent}"])
    quota_run = {"lock": threading.Lock(), "streak": 0, "stop": False}
    slots = [f"{variant}-{agent}-{r}" for r in range(1, reps + 1)]
    with cf.ThreadPoolExecutor(jobs) as ex:
        futs = [ex.submit(review, out, c, s, cfg, *trees[c["intro"]], quota_run) for s in slots for c in intros]
        broken = [f.exception() for f in cf.as_completed(futs) if f.exception()]
    if quota_run["stop"]:
        print(f"stopped after {QUOTA_STOP} quota failures in a row; rerun the same command later to resume")
    if broken:
        sys.exit(f"{len(broken)} of {len(futs)} reviews crashed and saved nothing; the first: {broken[0]!r}")


JUDGE_PROMPT = """Two items from one codebase follow. Note X is a remark someone wrote while reading an earlier
version of the code. Change Y is a later commit that repaired a defect (or several).

Question: does Note X describe a defect that Change Y repairs? Count it only when the note names the same faulty
behavior (the same wrong result, crash, or missed case), not merely the same function, file, or area. A note about
a different problem in the same lines is not a match. A note that names the right defect with a different fix
still is.

Note X
file: {file}
line: {line}
claim: {claim}
evidence: {evidence}
suggested fix: {fix}

Change Y message:
{message}

Change Y diff:
{diff}

Respond with ONLY a JSON object: {{"same_defect": true or false, "reason": "one sentence"}}"""


def question(case, f, who):
    """(judge, prompt): everything a judgment depends on, so equal questions share one answer."""
    return who, JUDGE_PROMPT.format(file=f["file"], line=f["line"], claim=f["claim"], evidence=f["evidence"],
                                    fix=f["suggested_fix"], message=case["fix_message"], diff=case["fix_diff"][:20000])


def judge(out, who, text):
    """{same, reason} from the other vendor, cached by question; None when the judge gave no answer."""
    key = hashlib.sha256(json.dumps([MODELS[who], text]).encode()).hexdigest()[:24]
    p = out / "judgments" / f"{key}.json"
    if p.exists():
        return json.loads(p.read_text())
    cwd = tempfile.mkdtemp(prefix="notes-")
    if who == "claude":
        argv = ["claude", "-p", "--output-format", "json", "--tools", "", "--model", MODELS["claude"],
                "--setting-sources", "user", "--no-session-persistence"]
    else:
        argv = ["codex", "exec", "-s", "read-only", "-c", 'approval_policy="never"', "--skip-git-repo-check",
                "-m", MODELS["codex"], "-o", os.path.join(cwd, "answer.txt"), "-"]
    stdout, stderr, rc, timed_out = runner._spawn(argv, text, cwd, 300)
    if who == "claude":
        env = base.extract_json(stdout)
        answer = base.extract_json(env.get("result") or "") if isinstance(env, dict) else None
    else:
        answer = base.extract_json(pathlib.Path(cwd, "answer.txt").read_text()) if os.path.exists(
            os.path.join(cwd, "answer.txt")) else None
    shutil.rmtree(cwd, ignore_errors=True)
    if not isinstance(answer, dict) or not isinstance(answer.get("same_defect"), bool):
        print(f"judge {who} gave no answer for {key}: {(stderr or stdout)[-300:]}", flush=True)
        return None
    v = {"same": answer["same_defect"], "reason": str(answer.get("reason") or ""), "judge": who}
    state.write_json(p, v)
    return v


def in_window(case, f):
    return isinstance(f.get("line"), int) and any(
        h["file"] == f["file"] and h["start"] - WINDOW <= f["line"] <= h["end"] + WINDOW for h in case["truth"])


def shown(case, prompt):
    """How many ground-truth hunks have at least one line in the diff text the reviewer was shown."""
    n = 0
    for h in case["truth"]:
        lines = git("show", f"{case['intro']}:{h['file']}").split("\n")[h["start"] - 1:h["end"]]
        n += any(len(l.strip()) > 3 and ("\n+" + l + "\n") in prompt for l in lines)
    return n


def _diff_files(intro):
    return set(git("diff", "--name-only", "--no-renames", f"{intro}^", intro).split())


def to_intro(repo, rev, intro, path, line):
    """`line` of `path` at `rev`, renumbered into `intro`; None when `rev` changed that line since `intro`."""
    shift = 0
    diff = changes.git(repo, "diff", "-U0", "--no-renames", rev, intro, "--", path)
    for m in re.finditer(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", diff, re.M):
        a, b, c, d = int(m[1]), 1 if m[2] is None else int(m[2]), int(m[3]), 1 if m[4] is None else int(m[4])
        if b and a <= line < a + b:
            return None
        old_next = a + b if b else a + 1          # the first old line after this hunk, and its new number
        if old_next > line:
            break
        shift = (c + d if d else c + 1) - old_next
    return line + shift


_SNAPSHOTS = {}


def _snapshot(run_dir, repo, request):
    """The snapshot a real run reviewed: the id the run recorded, else the one tagteam-review commit that holds
    its saved prompt's added lines. None when git no longer has it or more than one matches equally well."""
    if request.get("snapshot"):
        rev = f"{request['snapshot']}^{{commit}}"
        return changes.git(repo, "rev-parse", "-q", "--verify", rev, check=False).strip() or None
    if run_dir not in _SNAPSHOTS:
        prompts = sorted(run_dir.glob("*/prompt.txt"))
        scores = rubric_eval.snapshot_scores({"repo": str(repo), "prompt": prompts[0].read_text()}) if prompts else []
        top = max((s for _, s in scores), default=0)
        best = [c for c, s in scores if s == top]
        _SNAPSHOTS[run_dir] = best[0] if top >= 0.95 and len(best) == 1 else None
    return _SNAPSHOTS[run_dir]


def _finished(runs):
    """Run ids whose review finished with a verdict: a runs.jsonl action, no stop or skip reason, a verdict.json."""
    done = {r["run_id"] for r in state.read_jsonl(runs.parent / "runs.jsonl")
            if r.get("action") and not r.get("reason")}     # a stopped or skipped run records why
    return {i for i in done if (runs / i / "verdict.json").is_file()}


def production(case, runs=REAL_RUNS, repo=MAIN_CHECKOUT):
    """{"meta", "result"} like a replay slot: the findings that tagteam's finished real reviews of this repo reported
    between the introducing commit's parent and the fix; None (unknown) when no such verdict could be read. A
    finding in a ground-truth file is renumbered into the introducing commit. It is a candidate (`cand`) when it
    lands in the window, when its line changed since that commit, or when the reviewed snapshot is gone or
    ambiguous: the judge decides."""
    if not runs.is_dir():
        return None
    t0, t1 = (int(changes.git(repo, "log", "-1", "--format=%ct", s)) for s in (f"{case['intro']}^", case["fix"]))
    found, read = [], 0
    for run_id in sorted(_finished(runs)):
        d = runs / run_id
        try:
            if not t0 <= time.mktime(time.strptime(run_id[:15], "%Y%m%dT%H%M%S")) <= t1:
                continue
            request = json.loads((d / "request.json").read_text())
            if os.path.realpath(request.get("repo") or "") != os.path.realpath(repo):
                continue
            v = json.loads((d / "verdict.json").read_text())
        except (OSError, ValueError):
            continue
        read += 1
        for f in (v.get("blocking") or []) + (v.get("suggestions") or []) + (v.get("advisory") or []):
            hit = next((h["file"] for h in case["truth"] if f"/{f.get('file') or ''}".endswith("/" + h["file"])), None)
            f = {**f, "file": hit or f.get("file") or "", "by": f.get("reviewer") or "", "run": run_id}
            if hit:
                snap = _snapshot(d, repo, request)
                line = f["line"] if isinstance(f.get("line"), int) else None
                f["line_at_intro"] = to_intro(repo, snap, case["intro"], hit, line) if snap and line else None
                f["cand"] = f["line_at_intro"] is None or in_window(case, {**f, "line": f["line_at_intro"]})
            found.append(f)
    if not read:
        return None
    return {"meta": {"duration": None}, "result": {"findings": found}, "reads": None, "work": ""}


def candidate(case, f):
    return f["cand"] if "cand" in f else in_window(case, f)


def outcome(case, r, verdicts):
    """One slot's result for one bug. `caught` is None (unknown) when there is no record to read, or when a
    candidate went unjudged and none was judged the same defect."""
    if r is None:
        return {"ok": False, "caught": None, "quota": False, "duration": None}
    o = {"ok": r["result"] is not None, "quota": bool(r["meta"].get("quota_error")), "duration": r["meta"].get("duration")}
    if o["ok"]:
        fs = r["result"]["findings"]
        vs = [verdicts.get(id(f)) for f in fs if candidate(case, f)]
        same = sum(bool(v and v["same"]) for v in vs)
        o.update(caught=True if same else None if any(v is None for v in vs) else False,
                 unjudged=sum(v is None for v in vs), other=len(fs) - same, findings=len(fs),
                 near_miss=sum(f["file"] in {h["file"] for h in case["truth"]} and not candidate(case, f) for f in fs))
    return o


def unflagged(cases, per):
    """The bugs that finished real reviews are known not to have flagged; unknown ones are left out."""
    return [c for c in cases if per[c["id"], "prod-1"].get("caught") is False]


def score(out, jobs):
    cases, digest = _cases(out)
    slots = sorted({p.parent.name for c in cases for p in (out / c["intro"][:7]).glob("*/result.json")})
    rows, todo = {}, []
    for c in cases:
        r = rows[c["id"], "prod-1"] = production(c)
        todo += [(c, f, "codex" if f["by"] == "claude" else "claude") for f in (r["result"]["findings"] if r else [])
                 if candidate(c, f)]
    for c in cases:
        for s in slots:
            p = out / c["intro"][:7] / s / "result.json"
            if p.exists():
                r = rows[c["id"], s] = json.loads(p.read_text())
                todo += [(c, f, OTHER[s.split("-")[1]]) for f in (r["result"] or {}).get("findings") or []
                         if candidate(c, f)]
    with cf.ThreadPoolExecutor(jobs) as ex:
        asked = {id(f): question(c, f, who) for c, f, who in todo}
        unique = list(dict.fromkeys(asked.values()))       # two workers on one question would race on its cache file
        answers = dict(zip(unique, ex.map(lambda q: judge(out, *q), unique)))
    verdicts = {i: answers[q] for i, q in asked.items()}
    per = {}                     # (case, slot) -> outcome
    detail = ["# Candidate catches and verdicts", ""]
    for (cid, s), r in rows.items():
        c = next(x for x in cases if x["id"] == cid)
        o = per[cid, s] = outcome(c, r, verdicts)
        if not o["ok"]:
            continue
        work = out / c["intro"][:7] / s / r["work"]
        o["shown"] = shown(c, (work / "prompt.txt").read_text()) if (work / "prompt.txt").is_file() else 0
        if r.get("reads") is not None:
            o["beyond"] = sorted(set(r["reads"]["files"]) - _diff_files(c["intro"]))
            o["outside"] = r["reads"]["outside"]
        for f in r["result"]["findings"]:
            if candidate(c, f):
                v = verdicts.get(id(f))
                at = f" (line {f['line_at_intro']} at the introducing commit)" if f.get("line_at_intro") else ""
                detail += [f"## {cid} {s} `{f['file']}:{f['line']}`{at} [{f['severity']}]",
                           f"- claim: {f['claim']}", f"- fix: {c['fix_message'].splitlines()[0]}",
                           f"- verdict: {'none' if v is None else ('SAME' if v['same'] else 'different')}"
                           f" ({v['reason'] if v else ''})", ""]
    (out / "candidates.md").write_text("\n".join(detail))
    report(out, cases, ["prod-1"] + slots, per, _unpinned(out, digest, cases))


def _arm_stats(cases, slots, per, arm):
    reps = [s for s in slots if s.rsplit("-", 1)[0] == arm]
    caught = [sum(per.get((c["id"], s), {}).get("caught") is True for c in cases) for s in reps]
    unknown = sum((c["id"], s) in per and per[c["id"], s].get("caught", False) is None for c in cases for s in reps)
    done =[sum(per.get((c["id"], s), {}).get("ok", False) for c in cases) for s in reps]
    outs = [per[c["id"], s] for c in cases for s in reps if per.get((c["id"], s), {}).get("ok")]
    with_reads = [o for o in outs if "beyond" in o]
    return {"reps": len(reps), "caught": caught, "unknown": unknown, "done": done,
            "mean": statistics.mean(caught) if caught else 0,
            "complete": sum(not o["unjudged"] for o in outs), "planned": len(cases) * len(reps),
            "spread": max(caught) - min(caught) if caught else 0,
            "other": statistics.mean(o["other"] for o in outs) if outs else 0,
            "beyond": (sum(bool(o["beyond"]) for o in with_reads), len(with_reads)),
            "outside": sum(bool(o["outside"]) for o in with_reads),
            "failed": sum(1 for c in cases for s in reps if (c["id"], s) in per and not per[c["id"], s]["ok"]),
            "quota": sum(1 for c in cases for s in reps if per.get((c["id"], s), {}).get("quota")),
            "slow": sum(1 for o in outs if (o["duration"] or 0) > 240)}


def _arm_table(cases, slots, per, arms):
    lines = ["| arm | reps | caught per rep (of reviewed) | mean | spread | unknown | other findings / case | "
             "read beyond diff | read outside checkout | failed (quota) | over 240s |", "|---" * 11 + "|"]
    for a in arms:
        s = _arm_stats(cases, slots, per, a)
        caught = ', '.join(f'{c}/{d}' for c, d in zip(s['caught'], s['done']))
        lines.append(f"| {a} | {s['reps']} | {caught} | {s['mean']:.1f} | {s['spread']} | {s['unknown']} | " + (
            "- | - | - | - | - |" if a == "prod" else
            f"{s['other']:.1f} | {s['beyond'][0]}/{s['beyond'][1]} | {s['outside']} | {s['failed']} ({s['quota']}) | "
            f"{s['slow']} |"))
    return lines


def report(out, cases, slots, per, unpinned=None):
    arms = ["prod"] + sorted({s.rsplit("-", 1)[0] for s in slots} - {"prod"})
    st = {a: _arm_stats(cases, slots, per, a) for a in arms}
    missed = unflagged(cases, per)
    lines = ["# Review recall", "", f"{len(cases)} cases (bugs), {len({c['intro'] for c in cases})} introducing "
             "commits. Arm prod is tagteam's finished real reviews between the introducing commit and the fix. "
             "Unknown: no record to read, or a candidate the judge did not answer for and no match.", "",
             *_arm_table(cases, slots, per, arms), "",
             f"Only the {len(missed)} bugs that finished real reviews are known not to have flagged before the fix "
             f"({st['prod']['unknown']} unknown left out):", "",
             *_arm_table(missed, slots, per, arms[1:])]
    a, b = (_arm_stats(cases, [f"{arm}-{r}" for r in DECISION_REPS], per, arm) for arm in ("A-codex", "B-codex"))
    if unpinned:
        lines += ["", f"Decision rule (B vs A, codex): **not evaluated**. {unpinned}; replay into a fresh OUT."]
    elif any(x["complete"] < x["planned"] for x in (a, b)):
        lines += ["", "Decision rule (B vs A, codex): **not evaluated**. It needs reps 1-3 of every case in both arms, each "
                      "reviewed and fully judged. Complete: " +
                  ", ".join(f"{n} {x['complete']} of {x['planned']}" for n, x in (("A", a), ("B", b)))]
    else:
        gain = b["mean"] - a["mean"]
        fired = gain >= 3 and gain > max(a["spread"], b["spread"]) and b["other"] <= 1.5 * a["other"]
        lines += ["", f"Decision rule (B vs A, codex): gain {gain:+.1f} (needs >= 3), spread A {a['spread']} / B "
                      f"{b['spread']} (gain must exceed both), other findings per case {a['other']:.1f} -> "
                      f"{b['other']:.1f} (may rise at most 50%): **{'fires' if fired else 'does not fire'}**"]
    lines += ["", "| case | introducing commit | hunks shown | " + " | ".join(arms) + " |", "|---" * (len(arms) + 3) + "|"]
    for c in cases:
        cells = []
        for a in arms:
            marks = ""
            for s in [s for s in slots if s.rsplit("-", 1)[0] == a]:
                o = per.get((c["id"], s))
                marks += "-" if o is None else "?" if o.get("caught", False) is None else "F" if not o["ok"] else \
                    "Y" if o["caught"] else "n"
            cells.append(marks)
        sh = {per[c["id"], s]["shown"] for s in slots if "shown" in per.get((c["id"], s), {}) and s != "prod-1"}
        lines.append(f"| {c['id']} | {c['intro'][:7]} {c['intro_subject'][:50]} | "
                     f"{'/'.join(map(str, sorted(sh))) or '?'} of {len(c['truth'])} | " + " | ".join(cells) + " |")
    lines += ["", "Y caught, n missed, ? unknown, F review failed, - not run. Hunks shown: ground-truth hunks with a line in the "
                  "diff text the reviewer got (the rest were cut by the diff budget)."]
    (out / "report.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


def main():
    a = parse_args()
    out = a.out.resolve()
    if a.cmd == "mine":
        return mine(out)
    with rubric_eval._exclusive(out):
        if a.cmd == "run":
            run(out, a.variant, a.reps, a.agent, a.limit, a.jobs)
        else:
            score(out, a.jobs)


if __name__ == "__main__":
    main()
