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

- **Your code** (from the last run): `passed` · `suggestions` · `blocked` · `unresolved` · `running`.
- **tagteam itself**: a list of `Problem(level, who, what, fix)`, built in one place (`health.problems()`) from
  health.json, disabled.json, cooldowns, Codex hook trust, hook errors, and the last run's per-reviewer failures.
  `level` is `degraded` (reviews still run, with less coverage) or `broken` (this turn wasn't reviewed).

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

The today count moves to watch and the menu bar. A result older than a day drops out.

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

Send the full items once. While they stay open, later prompts get one line:

```
[tagteam] ● 2 open suggestions (rubric_eval.py:150, sandbox.py:59), not blocking; details sent earlier.
```

### Harnesses with no notice channel (Copilot, agy, OpenCode 2.x)

tagteam can't show them anything at Stop. So:
- `health.notice()` stamps a warning as shown only when the harness can show it.
- Broken problems go to the menu bar title, which every harness shares.
- `doctor` lists the undelivered notices.

### Menu bar

Title shows the worst tagteam problem, then the code state: `■ 1 · ✗ 2`, or just the person icon when all is
well. The dropdown leads with Problems (each row with its fix as the click action), then open issues, then
history. Health rows that are all `ok` are hidden.

### doctor

A reviewer whose health isn't `ok` gets `▲`/`■` with its reason, not `✓`. Unapproved or stale Codex hooks and
any needs-you item set exit code 1.

## Order of work

Each step ends in a check, and the first one makes the others small:

1. `health.problems()` plus tests over recorded states, including the 47 partial-failure runs.
2. Glyph table in `live.KINDS` split by axis; status line and completion notice render from (1).
3. Block message and once-then-one-line suggestions (`verdict.message`, `core.turn_start`).
4. Menu bar and watch render from (1); doctor's exit code.
5. Notice-less harnesses: don't spend the once-a-day notice, surface undelivered notices.

## Open decisions

- Glyphs: `▲`/`■` for tagteam problems, or plain words (`tagteam DEGRADED`, `tagteam BROKEN`)?
- Block message: cap evidence at about 300 chars, or keep it whole? The author fixes better with more evidence; you
  read less with less.
- Status line: drop `13 reviews today` entirely, or keep it at the end?
