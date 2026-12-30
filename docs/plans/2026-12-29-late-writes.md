# Plan: review what is written after a turn ends

Status: built 2026-12-30, with the changes to part 1 that the live runs called for.

## Problem

At each prompt, `turn_start` takes a new snapshot as the review baseline unless `ledger.unreviewed` finds this session's
own work since the last review. Work it can't see is absorbed into the new baseline and never reviewed. Reproduced on
`f11f4ec` with the hook test rig:

| Case | Reviewed today |
|---|---|
| A. A subagent's command starts before Stop and is still running at the next prompt | no |
| B. A `run_in_background` command writes after Stop | no |
| C. A subagent's command runs after Stop, in a repo too large to snapshot | no |
| D. A `run_in_background` command writes before Stop | yes, as a suggestion |
| E. You edit a file during a turn, in a repo too large to snapshot | yes, and it can block |

Causes:

- A: `unreviewed` ignores a pending call that started before the review point.
- B: the call closes at once with no changes, and nothing records that its process is still running.
- C: a skipped call closes with no changes, which reads as "wrote nothing".

How often: in this project, 7 of 703 shell commands ran in the background. Across all repos, 38 of 467 Stops since
2026-11-25 had a skipped call, in 3 repos. How often this lost a real change isn't recorded.

## Change

**1. Record background commands.** `parse_claude_shaped` forwards two more fields: the task id from PostToolUse's
`tool_response`, and Stop's `background_tasks`, the list of what is still running. A call whose response has a task id
closes as usual and leaves a job: `{call, agent_id, task, t0, repo}`, recorded even when the call's snapshot fails. That covers `run_in_background` and a command that
outran its timeout and was moved to the background, which never sets that flag.

- A Stop that no longer lists a job sets its `ended`. Task notifications aren't used: 3 of 11 commands had none.
- A subagent's command isn't listed by itself while its agent runs, and is killed when the agent finishes. So a
  subagent's job, and a call it never finished, end at the first Stop that lists no running agent.
- If Stop carries no list (an older Claude Code), a job stays open until the ledger's 24-hour limit.

**2. Keep the baseline while something may have written.** `unreviewed` also returns true for:

- a subagent's pending call, whenever it started, until it ends as in part 1. A main-agent call still pending after its own Stop was abandoned, so
  that one stays ignored;
- a job in this repo that is open, or that ended after the review point. A finished job is dropped only once the review
  point has moved past its end, so an interrupted turn can't lose its writes;
- a skipped call since the review point.

If the tree hasn't changed, the diff is empty and no review runs. Such a Stop now moves the review point too. Before, it
left it in place, so one skipped `ls` would have kept the baseline until the 24-hour limit.

**3. After a skipped call, only proven files can block.** Today one skipped call makes the ledger fall back to "all
own": every changed file can block, including your edits (E). Parts 1 and 2 bring more of those files into a review, so
the fallback has to go first. Instead, a window with a skipped call uses the labels the ledger already works out. A file
is own when this session's recorded calls on it chain unbroken, and a suggestion otherwise.

One exception stays, in every repo: a file with an open blocker keeps blocking in the fix rounds that follow, so your
edit to that same file can block too. Matching the old finding instead of the file would let a reworded blocker go.

Nothing has to remember which files changed late. An earlier draft kept a list of late files in the session, and each
way of moving the review point (a background review finishing, a rebuttal of the whole turn, a Stop that doesn't
advance) needed its own rule to keep that list right.

The other fallbacks stay "all own": hooks that didn't run, a ledger error, or the ledger turned off. There the ledger
has no labels to use. They were 1 of 467 Stops, not counting Stops outside a repo.

## Whose changes a background command makes

They are the session's own: the session started it. The promise is that *your* edits, and other sessions' edits, don't
block because of a background command. So if a background command writes while a foreground command is being recorded,
the ledger labels the file own, and it can block. That is the right author, though the wrong call. A write no call
covers is a suggestion, as in D.

What stays wrong is the limit the ledger already has: your edit during one of the session's recorded shell commands
counts as the session's (docs/attribution-redesign.md, "Residual").

## Cost

- While a background command is open, or after a skipped call, your own edits and a `git pull` between turns join the
  next review as suggestions. A large pull would make a large review. Today those are not reviewed.
- In a repo too large to snapshot, files the session changed only through shell commands can't block any more. Since
  2026-11-25, 7 Stops had both a skipped call and changes: 6 files were proven and 18 were not, and 5 of the 7 had no
  proven file. Their findings would still be shown, as suggestions. Edit and Write calls carry their own proof, unless
  something else also changed the file.

## Not covered

- Processes tagteam can't see: `cmd &`, `nohup`, daemons.
- Late writes outside the repo.
- Late shell writes in an `isolation: worktree` subagent's worktree. The repo's snapshot doesn't hold it, and only
  recorded calls show what changed there.
- Late writes with no later prompt in the session: no hook runs, so nothing can review them.

## Tests

- A, B and C are reviewed at the next Stop. B and C are suggestions. In A the subagent's call closes with its changes, so
  the file is own and can block. Each test failed on `main` first.
- E gives a suggestion. A file the session wrote with Edit or Write in the same turn still blocks.
- In a large repo, your edit between turns never blocks: not after an older background review finishes, not in a rebuttal
  with no new edits, and not after a Stop that doesn't move the review point.
- In a large repo, a background command that first writes after the next prompt gives a suggestion.
- A turn is interrupted before Stop, and another prompt follows: the job's writes are still reviewed.
- A Stop with no task list ends no job. A subagent's job and unfinished call end with the last running agent.
- A command that wrote nothing doesn't hold the baseline past the next Stop.
- A subagent file write that finishes after Stop still blocks (existing test).
- After the finished job's writes are reviewed, an edit between turns is not reviewed, as today.
- An abandoned main-agent call doesn't hold the baseline any longer than today.
- Three live runs first (Claude Code 2.1.358): a background command and one that outran its timeout, a foreground
  subagent's background command, and a background subagent's. They gave the rules in part 1.

All three parts go in one PR: part 2 is not safe without part 3.
