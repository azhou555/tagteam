# Review quality: do cross-vendor reviews catch real bugs?

This page measures how often a tagteam review catches a bug that later needed a `fix` commit. It also tests whether giving the reviewer more context about the author's intent catches more of those bugs. `scripts/review_recall.py` runs every step, and `tagteam/runner.py` records the files each reviewer opened.

## Question and decision rule

The question is whether variant B, which adds intent context, catches more real bugs than variant A, which is what tagteam sends today. The rule below was written and committed before the full run.

Variant B ships as a follow-up proposal when all three conditions hold for codex over 3 reps:

1. The mean number of caught bugs per rep for B, minus the mean for A, is at least 3.
2. That gain is larger than the rep-to-rep spread of A and larger than the spread of B. The spread is the largest catch count minus the smallest catch count across the reps of one arm.
3. The mean number of other findings per case for B is at most 1.5 times the mean for A.

The report evaluates the rule only when every case has a finished, fully judged review in reps 1 to 3 of both codex arms, and it uses only those reps. Otherwise it says how many are complete. The first run also pins the review settings, this script and the tagteam code that shape a prompt, so a later arm cannot run with a different diff budget or number of checks. If `cases.json` changed after the replay, or no settings were pinned, the report gives no decision. Each run also checks that every prompt is the one the experiment began with, since git's own settings can change a diff. A rerun retries the reviews that hit a usage limit and keeps every other result.

The rule was set for about 20 cases. An earlier rubric replay had a same-variant spread of 8 versus 12 to 13 findings, so each codex arm runs 3 reps.

## Cases

`review_recall.py mine OUT` builds `OUT/cases.json` from the `fix` commits on `main`:

1. For each `fix` commit, take the code lines it removed or changed. Code means files outside `tests/`, `docs/`, and `tasks/`, and not `*.md`.
2. Run `git blame -w -M -C` on the fix's parent for those lines. `-C` follows code that a refactor moved from another file, so a move commit is not blamed for code it only relocated.
3. Keep the fix when one commit introduced at least 60% of the blamed lines and that commit is not the root commit.
4. Record the ground truth. It is the blamed lines of that introducing commit in its own coordinates (file and line range, taken from blame's original line numbers), plus the fix's diff and message.

A fix that only adds lines has no line to blame, so `mine` skips it. `OUT/skipped.json` gives the reason for every skipped fix.

## Replay

`review_recall.py run OUT --variant A|B|C --reps N --agent codex|claude` reviews each introducing commit's diff:

- The tree is the introducing commit's tree. It comes from a scratch bare repo that holds only that commit and its ancestors, so `git log --all` in the sandbox cannot show the later fix.
- The sandbox and the reviewer process are tagteam's own: `sandbox.checkout` and `runner.run_one`. tagteam's state goes to `OUT/home`, never `~/.tagteam`.
- The prompt is what `runner.build_prompt` sends one reviewer. The tasks come from `router._assign` with a one-reviewer pool, so the reviewer takes every check the change asks for, as a lone reviewer does in production.
- Cases that share an introducing commit share its reviews.
- The deadline is 600 seconds. Production allows 240 seconds including setup. The report counts the reviews that ran past 240 seconds instead of losing them.

The three variants differ only in the request text:

- **A** is what tagteam sends today. The request is the saved turn prompt when a saved review prompt under `~/.tagteam/state/runs` shows at least 95% of the commit's added code lines. Otherwise the commit message stands in for the request.
- **B** is A plus a `## Background` section. That section has the 5 earlier first-parent commit messages and the full text of every `docs/*.md` or `tasks/*.md` file that the diff touches or that the commit message names, as of the introducing commit.
- **C** is the diff alone, with no request text.

The text that the replay adds has none of the words eval, benchmark, test case, judge, rubric, experiment, score, or recall. The repo's own commit messages and notes do use some of those words, because the repo has a rubric replay script. The replay keeps that text as it is, since an organic review would show it too.

## Scoring

`review_recall.py score OUT` writes `OUT/report.md` and `OUT/candidates.md`:

1. A finding is a candidate catch when its file matches a ground-truth hunk and its line is within 5 lines of that hunk.
2. A judge from the other vendor reads each candidate. Codex findings go to Claude (`claude-opus-5-5`, no tools), and Claude findings go to Codex (`gpt-6.2-sol`). The judge sees the finding, the fix's message, and the fix's diff under the neutral labels "Note X" and "Change Y". It answers whether the note describes a defect that the change repairs.
3. A bug counts as caught in a review when the judge matches at least one of that review's findings to it.
4. Every other finding counts as an "other finding". An other finding is not necessarily false. It can be a real problem that no later commit fixed.

The pilot showed that many fixes answered a finding from a real tagteam review, so `score` also judges an arm named `prod`. That arm holds the findings that tagteam's real reviews of this repo raised between the introducing commit's parent and the fix, read from `~/.tagteam/state/runs`. Each one goes through the same window and the same judge, with the judge's vendor picked against the real reviewer. The report then repeats the recall table for the bugs that no real review flagged. Those bugs are the ones that actually got past review. This arm was added after the pilot and before the full run, and the decision rule did not change.

The report also counts near misses. A near miss is a finding in a ground-truth file that falls outside the window or has no line number. It also records, per case, how many ground-truth hunks had a line in the diff text the reviewer was shown. A hunk that the diff budget cut out tells you a miss came from truncation.

## File reads

`runner.run_one` now writes `reads.json` next to each reviewer's `prompt.txt`:

```json
{"calls": 12, "files": ["tagteam/core.py", "tagteam/verdict.py"], "outside": []}
```

`calls` counts the reviewer's tool calls. `files` lists the files inside the checkout that a call named, repo-relative. `outside` lists files outside the checkout, `~`-relative. Codex runs with `--json` and reads files only through shell commands, so the names come from the words of each finished command that are existing files. Claude runs with `--output-format stream-json --verbose`, and the names come from `Read` and `Grep` paths and from `Bash` commands. Both are best effort: `git show HEAD:path` and globs are not counted. The replay reports a review as reading beyond the diff when `files` holds a file that the diff does not touch.

## Results

Results follow the runs.
