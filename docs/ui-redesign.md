# UI redesign: compact messages, problems you can't miss

Goal: every message is short, and when tagteam itself is broken you know it at a glance, on every harness.

Status: proposal (2026-11-28). Nothing here is built yet.

## What's wrong today

Measured against `~/.tagteam` on 2026-11-28 (373 runs) and this session's transcript.

1. **Two meanings share one glyph.** `⚠` marks "your code has open issues" (Unresolved) and nine kinds of
   "tagteam is broken" (Not reviewed, Review failed, Interrupted, hook errors, needs-you, disabled, repo changed,
   paused, approve hooks). `✗` is both "changes requested" and "this reviewer crashed". You can't tell from the
   glyph whether to fix your code or fix tagteam.
2. **Some broken states never reach you.**
   - Paused, demoted and disabled reviewers are absent from the status line, and SwiftBar draws them in gray like
     `ok`. The log has 15 pauses and 4 disables.
   - Unapproved or stale Codex hooks (reviews silently don't run) show only in `doctor`, which exits 0.
   - Copilot and agy authors get no notices at all (`encode(notice=False)`), yet `health.notice()` marks the
     once-a-day warning as shown. Two Copilot sessions hold notices that were never delivered.
   - 47 runs where some reviewers failed rendered as `✓ Review passed` or `✗ Changes requested`.
3. **Failures don't say why.** "every reviewer errored or timed out" for a run where both timed out (rc -9 at
   239s). 21 runs say "no listed reviewer is available" for quota, paused, disabled and not-installed alike.
4. **Problems come last.** The status line puts warnings after `· 13 reviews today`, so truncation cuts them first.
5. **Model-facing text is long and repeats.** A block message is 1.7–2.5k chars (wraps to 30+ rows). The
   "Open suggestions" context (about 1.7k chars) is re-sent on every prompt until a verdict closes it; in this
   session items came back up to 3 times.

## The model: two axes, one source

Every surface answers two separate questions, and renders both from one structure:

- **Your code**: the session's outstanding findings (`prior`, open until a verdict closes them) plus the last
  run's outcome: `passed` · `suggestions` · `blocked` · `unresolved` · `running`. A verdict may close only the
  findings its covered kinds rechecked. Today `core._review` replaces `prior` with the merged findings whenever
  any reviewer returns, so a design suggestion on a changed file disappears when the design reviewer failed and
  the code reviewer passed. That is a bug to fix first (tasks/todo.md), or `✗ N open` undercounts.
- **tagteam itself**: a list of `Problem(level, scope, who, what, fix)`, built in one place
  (`health.problems(run=None)`). Scope decides the level:
  - **This turn** (from the caller's run: the session's run for the status line, the latest run for watch and the
    menu bar). Coverage is judged per artifact kind (code, design, plan) after fallbacks: a kind is covered when
    at least one usable verdict reviewed it. `broken` (`■`) when no kind is covered. `degraded` (`▲`) when some
    kind is uncovered, named in the warning (`▲ design not reviewed: agy timed out`). A failed reviewer whose
    work a fallback finished is no problem at all; it stays in the run details. A turn problem drops out with
    its run's text after a day, so a stale failure never outlives the timestamp that dates it.
  - **Maintenance** (from health.json, disabled.json, cooldowns, Codex hook trust, hook errors): shown apart from
    the turn, as `▲`, because an agy login failure costs nothing to a session that never routes to agy.
    An item clears once the source says healthy again; a turn-scoped item goes with its run.
- **Reasons come from the run, not from today's health.** A health snapshot can't say why a reviewer was missing
  an hour ago. The run records, at the point of decision, each assigned reviewer's outcome (`ok`, `timeout` with
  seconds, `auth`, `error`) and each routing exclusion (`paused`, `disabled`, `quota reserve`, `not installed`,
  `demoted`). Today `router.route()` collapses these into "no listed reviewer is available" and timeouts live
  only in history.jsonl. Older runs without the fields render a generic reason.

Glyphs split by axis and are never reused across them:

| Axis | State | Glyph | Color |
|---|---|---|---|
| code | passed | `✓` | green |
| code | suggestions | `●` | blue |
| code | blocked / unresolved | `✗` | red |
| code | running | `⟳` | amber |
| tagteam | degraded | `▲` | amber |
| tagteam | broken | `■` | red |

A reviewer that crashed becomes a tagteam problem (`▲ agy timed out`), not a `✗`.

## Per surface

### Claude status line: problems first, counts last

```
now:      tagteam ⚠ Unresolved: 2 issues still open after 2 fix rounds · 37m ago · 13 reviews today · ⚠ 2 hook errors (24h) · ⚠ agy: not logged in → log in to agy
proposed: tagteam ■ agy: log in · ▲ 2 hook errors │ ✗ 2 open · 37m
healthy:  tagteam ✓ passed · 2m
```

The today count moves to watch and the menu bar. `✗ 2 open` comes from the session's outstanding findings,
so it stays as long as they're open. Only the last run's text and age (`37m`) drop out after a day.
Turn problems sit left of `│`; maintenance items follow them, so truncation cuts history before problems.

### Completion notice (all harnesses that show one)

```
now:      [tagteam] ✓ Review passed: no blocking issues, 3 minor notes · agy, claude reviewed 57 changed lines in 49s
proposed: [tagteam] ✓ passed · 3 notes · agy, claude · 57 lines · 49s

now:      [tagteam] ⚠ Review failed: every reviewer errored or timed out · unavailable: opencode, agy
proposed: [tagteam] ■ not reviewed: opencode, agy timed out (240s) → tagteam watch
```

### Block message to the author

Keep what the author needs to fix correctly: the claim, the location, and the evidence. Cap evidence at about
300 chars, and drop `Fix:` when it restates the claim. One header line instead of two.

```
[tagteam] ✗ 3 to fix (codex, agy · round 2/2). Disagree? Say why; reviewers read your reply.
1. scripts/rubric_eval.py:150 [major] A resumed replay can record output from a killed attempt.
   Evidence: _spawn starts Codex in its own session, so it outlives the parent and shares out.json …
   Fix: one output file per attempt.
```

### Open suggestions at the next prompt

Send each item in full once, tracked per issue digest in the session file. A prompt with no new items gets one
line; any newly opened or newly demoted item is sent in full, with the already-sent ones still one line:

```
[tagteam] ● 2 open suggestions (rubric_eval.py:150, sandbox.py:59), not blocking; details sent earlier.
```

### Harnesses with no notice channel (Copilot, agy, OpenCode 2.x)

tagteam can't show them anything at Stop. Copilot and agy can't take added context at the next prompt either,
and OpenCode 2.x drops `notice()`. Today `opencode.AUTHOR.can_notice` is `True` for every version, and
`cli.hook` attaches `_notice()` only to an allow with a message.
- `can_notice` becomes per version: OpenCode reports its major version to the plugin, and 2.x is notice-less.
- `health.notice()` stamps a warning as shown only when the harness showed it.
- A `broken` turn on a notice-less harness, or a hook that failed before any run existed (config error,
  unexpected exception: today an allow message or `{}`), raises a desktop notification (`osascript` on macOS, `notify-send` on
  Linux when present), at most one per harness and session per hour. Hook failures go through the same path as a failure event
  keyed by harness and session, without a fake run. This is the only channel that works without SwiftBar.
- Otherwise: the menu bar title where SwiftBar is installed, and `tagteam watch` as the documented live view.
  `doctor` lists undelivered notices.

### Menu bar

Title shows the worst tagteam problem, then the code state: `■ 1 · ✗ 2`, or just the person icon when all is
well. The dropdown leads with Problems (each row with its fix as the click action), then open issues, then
history. Health rows that are all `ok` are hidden.

### doctor

A reviewer whose health isn't `ok` gets `▲`/`■` with its reason, not `✓`. Unapproved or stale Codex hooks and
any needs-you item set exit code 1.

### `hooks.on_review`

`TAGTEAM_OUTCOME` keeps its current values (the code axis). A new `TAGTEAM_PROBLEMS` carries the turn's problems
as `level:who:what` items joined by `;`, empty when none, so existing scripts keep working.

## Order of work

Each step ends in a check, and the first one makes the others small:

0. Fix the partial-review bug above: a verdict closes only findings its covered kinds rechecked.
1. Record reviewer outcomes, routing exclusions and per-kind coverage on the run (`core._review`, `router.route`); then
   `health.problems(run)` with tests over recorded states, including the 47 partial-failure runs.
2. Glyph table in `live.KINDS` split by axis; status line and completion notice render from (1).
3. Block message and once-then-one-line suggestions (`verdict.message`, `core.turn_start`).
4. Menu bar and watch render from (1); doctor's exit code.
5. Notice-less harnesses: don't spend the once-a-day notice, surface undelivered notices.

## Open decisions

- Glyphs: `▲`/`■` for tagteam problems, or plain words (`tagteam DEGRADED`, `tagteam BROKEN`)?
- Block message: cap evidence at about 300 chars, or keep it whole? The author fixes better with more evidence; you
  read less with less.
- Status line: drop `13 reviews today` entirely, or keep it at the end?
