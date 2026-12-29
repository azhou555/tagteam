# UI redesign: compact messages, problems you can't miss

Goal: every message is short, and when tagteam itself is broken you know it at a glance, on every harness.

Status: decided 2026-11-28, built on branch `ui/two-axes`. Decisions: symbols (`▲`/`■`), findings sent whole, no review count,
and as little as possible inside Claude Code: the status line and notices carry only what needs you now, and
everything else lives in the menu bar.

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
  run's outcome: `passed` · `suggestions` · `blocked` · `unresolved` · `running`. Each finding is attributed by its file, before `dedupe`: the file's kind (classification gives every path
  exactly one of code, design, plan) and the lenses the raising reviewer held for that kind form its slots, so
  a reviewer that held code/correctness and design/design tags a design-file finding design/design only. It is
  stored as (slot, path) pairs, kept as a set through `dedupe`. A verdict closes a finding only when one of its
  (slot, path) pairs was covered this run. A finding on a file outside the reviewed paths stays open, as `core.review()`
  does today: an unrelated diff never rechecks it. A finding with no file, or a legacy finding with a file but no
  slot metadata, closes only on a fully covered verdict that reviewed that file (fileless: any fully covered verdict). Uncovered changes are not
  absorbed either: a partial allow keeps the review point (like `hold`) and persists the uncovered
  (slot, path) pairs in the session. The next Stop routes those slots on those paths in addition to whatever
  its own diff needs, even if nothing changed or the diff dropped to a lower tier, and only covered slots
  are dropped from the list. Owed lenses are assigned first, so a pool shorter than the tier fills the
  missing slot, not one that already passed. An owed pair a retry couldn't reach stays owed only while retries
  make progress: a retry that covered none of the earlier owed pairs drops them, keeping only its own new
failures (a `▲`, not an endless hold). A turn
  at its round cap stops retrying; the owed pairs carry into the next turn's first Stop. A repeat of an
  unrechecked blocker keeps the blocker's gate and its own (slot, path) pairs, so only the slots that raised it
  can close it. A verdict may close only the
  findings its covered assignments rechecked, and only a fully covered verdict goes in the verdict cache (today
  `limits.remember` caches any verdict, so a same-digest Stop after a partial allow skips the missing review). Today `core._review` replaces `prior` with the merged findings whenever
  any reviewer returns, so a design suggestion on a changed file disappears when the design reviewer failed and
  the code reviewer passed. That is a bug to fix first (tasks/todo.md), or `✗ N open` undercounts.
- **tagteam itself**: a list of `Problem(level, scope, who, what, fix)`, built in one place
  (`health.problems(run=None)`). Scope decides the level:
  - **This turn** (from the caller's runs: the session's latest run for the status line; for watch and the
    menu bar, the latest run of each session younger than a day, so one session's healthy review never hides
    another's unreviewed turn; the title shows the worst, the dropdown names each affected session). Coverage is judged per slot, an artifact kind plus its lens (code/correctness,
    code/tests, design/design, ...). The expected slots come from the configured reviewer count per tier
    (`per_change`) before availability filtering, so a slot routing couldn't fill is recorded as uncovered with
    its routing reason (`code/tests: no eligible reviewer`). After fallbacks: an assignment is covered when a usable verdict came back
    for it, from its reviewer or the fallback that inherited it. `broken` (`■`) when no assignment is covered. `degraded` (`▲`)
    when some are not, named in one compact warning (`▲ code/tests not reviewed: agy timed out`). A failed reviewer whose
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

### Claude status line: only what needs you

```
now:      tagteam ⚠ Unresolved: 2 issues still open after 2 fix rounds · 37m ago · 13 reviews today · ⚠ 2 hook errors (24h) · ⚠ agy: not logged in → log in to agy
proposed: tagteam ■ not reviewed │ ✗ 2 open
running:  tagteam ⟳
healthy:  tagteam ✓
```

No counts, ages, reviewer names, or maintenance items: those are in the menu bar. The line shows this
session's turn problem (`■`/`▲` with at most three words) and its open findings (`✗ N open` / `● N`), both
taken from the session's state, and `✓` otherwise. `✗ 2 open` stays as long as the findings are open.

### Completion notice: silent unless something's wrong

In Claude Code a passed or suggestions-only review prints nothing (the status line shows `✓` or `● N`), and the
"Reviewing in the background" line goes too (the status line shows `⟳`). A notice prints only for a turn
problem, on one line, with the reason from the run:

```
[tagteam] ■ not reviewed: opencode, agy timed out (240s)
[tagteam] ▲ design not reviewed: agy timed out
```

Harnesses without a status line (Codex) keep a one-line result at the next prompt: `[tagteam] ✓ passed`.

### Block message to the author: findings whole

Each finding keeps its claim, location, evidence and fix in full, minor notes included (today they're one line
each, at most 8; they become whole like the rest): the author fixes better with all of it. Only
the header shrinks to one line:

```
[tagteam] ✗ 3 to fix (codex, agy · round 2/2). Disagree? Say why; reviewers read your reply.
```

### Open suggestions at the next prompt

Send each item in full once, tracked per issue digest in the session file. A prompt with no new items gets one
line; any newly opened or newly demoted item is sent in full, with the already-sent ones still one line:

```
[tagteam] ● 2 open suggestions (rubric_eval.py:150, sandbox.py:59), not blocking; details sent earlier.
```

A suggestion closes three ways: a review that re-checks its file and no longer raises it; the author declining it
with `tagteam dismiss <file:line> --session <id> --reason "..."` (the suggestion list prints the session id; the
location alone works when only one session has it open). Reviewers get the reason in a "Declined earlier" section,
and a repeat below blocker severity stays closed whatever the review's mode, including from a review already
running when the dismissal landed; only a blocker comes back. Or its file going away (deleted, or ignored by the
git checkout that owns it, so a live nested worktree keeps its findings), which closes it at the next review. Blockers can't be
dismissed: the author argues them in the reply, which reviewers read.

### Harnesses with no notice channel (Copilot, agy, OpenCode 2.x)

tagteam can't show them anything at Stop. Copilot and agy can't take added context at the next prompt either,
and OpenCode 2.x drops `notice()`. Today `opencode.AUTHOR.can_notice` is `True` for every version, and
`cli.hook` attaches `_notice()` only to an allow with a message.
- `can_notice` becomes per version: OpenCode reports its major version to the plugin, and 2.x is notice-less.
- `health.notice()` stamps a warning as shown only when the harness showed it.
- A `broken` or `degraded` turn on a notice-less harness, or a hook that failed before any run existed (config error,
  unexpected exception: today an allow message or `{}`), raises a desktop notification (`osascript` on macOS, `notify-send` on
  Linux when present), at most one per harness and session per hour. Hook failures go through the same path as a failure event
  keyed by harness and session, without a fake run. This is the only channel that works without SwiftBar.
- Otherwise: the menu bar title where SwiftBar is installed, and `tagteam watch` as the documented live view.
  `doctor` lists undelivered notices.

### Menu bar

The menu bar is where detail lives, since it stays out of the agent's interface. Title: the worst tagteam
problem, then the code state (`■ · ✗ 2`), or just the person icon when all is well. Dropdown, in order:
1. Problems: turn problems with their reasons, then maintenance items (paused, disabled, needs you, hook trust,
   hook errors), each row's click action being its fix.
2. Open issues (blocking, then not blocking, then minor notes from the advisory list), per session, uncapped
   with a submenu per section past 8. Each row opens the full finding (claim, location, evidence, fix),
   rendered from the run's saved verdict, so findings that never reach the agent are still readable.
3. Running reviews.
4. History: reviews today and this week (the counts removed from the status line), recent runs.

Health rows that are all `ok` are hidden.

**Compact pass (2026-12-28).** The dropdown measured 821 × 547 pt with 21 rows for four suggestions. It now
keeps one short row per problem, open issue and running review, and moves the rest (minor notes, recent
reviews, counts) into submenus: 431 × 224 pt and 8 rows for the same state. This replaces parts of the list above:
- Color is on the icon or the problem row, not on every line. Rows truncate; the full text is in the submenu or tooltip.
- A finding's row is its claim, with file and line on the right. Severity, path, reviewers and session moved to its submenu.
- 5 findings per section before "N more…" (was 8). The title shows `⟳` without a ticking time.
- Refresh is gone: the item already updates every second.

### doctor

A reviewer whose health isn't `ok` gets `▲`/`■` with its reason, not `✓`. Unapproved or stale Codex hooks and
any needs-you item set exit code 1.

### `hooks.on_review`

`TAGTEAM_OUTCOME` keeps its current values (the code axis). A new `TAGTEAM_PROBLEMS` carries the turn's problems
as `level:who:what` items joined by `;`, empty when none, so existing scripts keep working.

## Order of work

Each step ends in a check, and the first one makes the others small:

0. [x] Fix the partial-review bug above: a verdict closes only findings its covered assignments rechecked, and only
   a fully covered verdict is cached. Regression cases, through the Stop handler: mixed-kind review with one
   kind timing out keeps that kind's suggestion open; a partial allow with no findings followed by an unchanged
   Stop re-reviews the uncovered slot; one eligible reviewer for a two-slot tier leaves `code/tests` uncovered;
   a code-only verdict leaves open a design finding from a mixed-assignment review; a large partial review
   followed by a smaller diff on the same paths still reruns the outstanding tests slot.
1. [x] Record reviewer outcomes, routing exclusions and per-kind coverage on the run (`core._review`, `router.route`); then
   `health.problems(run)` with tests over recorded states, including the 47 partial-failure runs.
2. [x] Glyph table in `live.KINDS` split by axis; status line and completion notice render from (1), with the
   Claude Code footprint above (silent pass, no background line, short status line).
3. [x] One-line block header (findings unchanged) and once-then-one-line suggestions (`verdict.message`,
   `core.turn_start`).
4. [x] Menu bar and watch render from (1); doctor's exit code.
5. [x] Notice-less harnesses: don't spend the once-a-day notice, surface undelivered notices.
