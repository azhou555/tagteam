# Plan: review what is written after a turn ends

Status: proposed 2026-12-29. No code changed yet.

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

**1. Record background commands.** `parse_claude_shaped` forwards two more fields: `tool_input.run_in_background` from
PreToolUse and the task id from PostToolUse's `tool_response`. Until PostToolUse, the call is in `pending` as today. Then
it closes as usual and leaves a job: `{call, task id or none, t0, repo, ended: none}`.

- The `<task-notification>` prompt that names the id sets `ended`.
- PostToolUseFailure means the command never started, so it leaves no job.
- A job with no task id, or whose notification never comes, stays open until the ledger's 24-hour limit.

**2. Keep the baseline while something may have written.** `unreviewed` also returns true for:

- a subagent's pending call, whenever it started. A main-agent call still pending after its own Stop was abandoned, so
  that one stays ignored;
- a job in this repo that is open, or that ended after the review point. A finished job is dropped only once the review
  point has moved past its end, so an interrupted notification turn can't lose its writes;
- a skipped call since the review point.

If the tree hasn't changed, the diff is empty and no review runs.

**3. Late changes never block unless the ledger proves they are the session's own.** "Proves" is today's rule: the
session's calls on the file chain unbroken. This matters only when the ledger falls back to "all own", which would let
your edits, or a background command's writes, block. In that fallback, a file without proof is a suggestion when either:

- **it changed between turns.** Every Stop saves its snapshot, including one that returns early because nothing changed.
  Each prompt adds the files that differ from that snapshot to a `late` list. The list grows while the baseline is kept,
  and only `_advance` clears it, like `touched`. A Stop that doesn't move the baseline can't drop a file from it;
- **something from an earlier turn could still have been writing during this one:** a job or a subagent call that began
  before this turn and hadn't ended when it started. A write can then land after the prompt's snapshot, so every
  unproven file in that Stop counts as late.

## Cost

- While a background command is open, or after a skipped call, your own edits and a `git pull` between turns join the
  next review as suggestions. A large pull would make a large review. Today those are not reviewed.
- In a repo too large to snapshot, while a background command from an earlier turn is open, what the session's own
  shell commands write can't block. Its Edit and Write calls still can, since they carry their own proof.

## Not covered

- Processes tagteam can't see: `cmd &`, `nohup`, daemons.
- Late writes outside the repo.
- E itself: changes during a turn in a large repo still count as the session's own.
- Late writes with no later prompt in the session: no hook runs, so nothing can review them.

## Tests

- A, B and C are reviewed at the next Stop, as suggestions. Each test must fail on `main` first.
- A notification turn is interrupted before Stop, and another prompt follows: the job's writes are still reviewed.
- In a large repo, a background command that first writes after the next prompt gives a suggestion, never a blocker.
- In a large repo, your edit between turns stays a suggestion across Stops that don't move the baseline: a background
  review still running, a timed-out wait, an owed reviewer, and a Stop with no change.
- A job with no task id, and one whose start failed.
- A subagent file write that finishes after Stop still blocks (existing test).
- After the finished job's writes are reviewed, an edit between turns is not reviewed, as today.
- An abandoned main-agent call doesn't hold the baseline any longer than today.
- One live run first: a background command that writes after Stop, with real hook payloads. It must confirm that
  PostToolUse carries the task id, which so far is seen only in transcripts. There, 8 of 11 background commands had a
  notification naming the same id.

All three parts go in one PR: part 2 is not safe without part 3.
