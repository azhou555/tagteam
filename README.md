# tagteam

When a coding agent finishes a turn that changed code, a design doc, or a plan, a _different_ agent
reviews the change, read-only. For a large change, a plan or a design, the author waits for the review and
is told to fix any real problem before the turn ends. A small code change is reviewed in the background
instead, and its findings come back as suggestions. Built around Claude Code and Codex reviewing
each other; Copilot CLI, Antigravity (`agy`) and OpenCode are [optional](#optional-agents). Hooks fail open: if
tagteam breaks, your agent is never blocked.

Everything stays on your machine. tagteam calls the agent apps you already have installed and logged in;
it makes no calls to model providers of its own and sends nothing anywhere else.

Design notes: [DESIGN.md](DESIGN.md) and
[the packaging spec](docs/specs/2026-10-26-packaging-design.md).

## Install

You need Python 3.11+, `git`, [`uv`](https://docs.astral.sh/uv/) (or `pipx`), and at least two of the
supported agents installed and logged in with your own account: one to write, one to review. Claude Code and
Codex are the pair it sets up by default.

```sh
uv tool install git+https://github.com/azhou555/tagteam@v0.2.0
# or, from a clone:  uv tool install ./tagteam
```

`@v0.2.0` pins a tested release; [tags](https://github.com/azhou555/tagteam/tags) lists newer ones. Drop the
`@…` to track `main`.

This puts a `tagteam` command on your PATH (`uv tool update-shell` if it isn't). Everything tagteam writes
into your agents' config calls that installed command by absolute path.

## First run

```sh
tagteam install
```

`install` first says what tagteam is and lists the agents it found (installed, credentials found, tagteam
hooks in place). It needs at least two. Then it asks, shows what it will change, and writes nothing until
you confirm:

1. **Consent.** It lists the agents that could review, each with the model it reviews with, and says that
   each one **receives your diffs**. You pick which may review and in what order (↑/↓, space, enter). Your
   saved list is preselected; picking none saves none. Then you pick **whose turns get reviewed** (every
   agent, unless you've changed it); an agent you leave out works unreviewed. This second picker shows only
   on a terminal; scripts use `--authors`.
2. **Summary.** One line per file: tagteam's hooks added, updated or already up to date, the Claude status
   line taken over (your own command still runs), the config keys it will save, and the menu bar item.
   `Apply? [Y/n]`. `--dry-run` prints the same summary plus a diff of each file, and stops.
3. **Hooks.** It adds tagteam's hooks to each agent's own config (`~/.claude/settings.json`,
   `~/.codex/hooks.json`, `~/.copilot/hooks/tagteam.json`, `~/.gemini/config/hooks.json`, and for OpenCode a
   plugin, `~/.config/opencode/plugins/tagteam.js`, that leaves your other plugins alone). It only merges:
   every entry it adds is tagged, your own hooks are untouched, and a backup is saved next to each file as
   `*.tagteam-bak-<time>` each time it writes one (the `updated` line names it). Each file is replaced in
   one step, so a failed write leaves it as it was. Re-running replaces only tagteam's own entries, so after
   any failure, fix the cause and run `tagteam install` again. It wires Claude Code and Codex if installed, plus
   any [optional agent](#optional-agents) it already wired; `--agents claude,codex` names them explicitly.
4. **Next steps.** Codex approval if needed, a first change to try, and `tagteam doctor`'s health check.

On a terminal each agent has its own color (claude orange, codex mint, copilot lavender, agy blue,
opencode khaki), what
will change is highlighted, and what stays as it is is dimmed. Set `NO_COLOR=1` for plain text; piped
output is always plain.

tagteam never sends code to an agent just because it is installed. The list is saved as `reviewers.use`
in `~/.tagteam/config.toml`, and **with no list, nothing is reviewed**: hooks run, turns are allowed, and
you see `■ not reviewed: no reviewers configured → tagteam install`.

Non-interactive installs (scripts, CI images) give the consent on the command line:

```sh
tagteam install --yes --reviewers codex,claude        # in preference order
tagteam install --yes                                 # no prompt or confirm; keeps your saved reviewer list
tagteam install --authors claude,codex                # limit whose turns get reviewed
tagteam install --no-menubar                          # leave SwiftBar and the Spotlight launcher alone
```

Two follow-ups:

- **Codex asks you to approve the hooks.** Open `codex`, type `/hooks`, and trust the four tagteam hooks.
  Codex will not run new or changed hooks until you do, and it asks again after any `tagteam install` that
  changes them.
- Run `tagteam doctor` (see [Doctor](#doctor)) to confirm everything is wired.

After that, work normally. A review runs when a turn ends with at least 5 changed lines (any change in later
rounds, or while earlier issues are still open). Findings arrive as a message starting with `[tagteam]`.
Reviewers also see the turn's git activity (new commits, rewritten history, pushes), but git activity alone
never starts a review.

Skip reviews with `TAGTEAM=off claude` (one session) or `touch <repo>/.tagteam-off` (one repo).

## Blocking and non-blocking reviews

Every change falls into one tier: `high_risk` (a path matched by `classify.risk`), `docs` (a plan or a
design doc), `large` (a code change of at least `review.large_lines` lines), or `small` (any other code
change). `review.blocking` says which tiers make the author wait:

```toml
[review]
blocking = { small = false, large = true, high_risk = true, docs = true }   # the defaults
```

- **Blocking review.** The turn ends only after the review. Issues at or above `review.block_at` are sent
  back to the author (`✗ Changes requested`), who fixes them or says why not, for up to
  `limits.max_rounds_per_turn` rounds plus a last confirm review. The confirm review can't block, so it runs
  in the background and its result shows in the status line. The message to the author has a one-line
  header, `[tagteam] ✗ 3 to fix (codex, agy · round 2/2). Disagree? Say why; reviewers read your reply.`, then
  every finding whole (claim, location, evidence, fix), suggestions and minor notes included. It ends by
  asking the author to finish with a short answer to your request, so that answer stays the last thing you
  read instead of sitting above the review.
- **Non-blocking review.** The turn ends at once; in Claude Code the status line shows `tagteam ⟳`. The
  review runs on its own, against the tree the turn ended with, and spends none of the
  turn's rounds. Its issues become suggestions (`● Suggestions: N issues, not blocking`). At the start of the
  next prompt, Claude Code, Codex and OpenCode get the open suggestions as context labelled "not blocking; fix when
  convenient". Each one is sent whole once; later prompts get one line listing where they are
  (`[tagteam] ● 2 open suggestions (a.py:150, b.py:59), not blocking; details sent earlier.`), and a newly
  opened or newly demoted one is sent whole again. Copilot and agy can't take added context at that point, so there the suggestions show only
  in the status line and the menu bar. A suggestion stays open until a later review re-checks its file and no
  longer raises it, its file is deleted or ignored by git, or you decline it:
  `tagteam dismiss tagteam/sandbox.py:59 --reason "git itself fails in that layout"` (add the `--session` the
  suggestion list shows when several sessions have it open). Reviewers see the reason and a repeat stays closed
  unless it comes back as a blocker. A blocker can't be dismissed; say why in your reply instead.
  Codex has no status line tagteam can use, so there the turn ends with `the result shows at your next
prompt (live: tagteam watch)`, and your next prompt shows the result once as `↳ Hook · [tagteam] …`
  (a blocker instead stops the next turn, as above).

**OpenCode.** OpenCode has no hook that holds a turn open, so its plugin reviews when the session goes idle.
On a block it sends the findings back as your next prompt (`[tagteam] Cross-review by …`), and OpenCode starts
a new turn to fix them; the rounds and the confirm review work as above. If you send a prompt of your own
before the review finishes, the findings aren't sent and stay open for the next turn instead. Notices, such as
the background-review line, appear as a toast in the TUI. A subagent's edits count toward the turn of the
session that started it. Headless `opencode run` exits as soon as the session is idle, so the plugin does
nothing there; `opencode run --attach` to a running `opencode serve` is reviewed like the TUI. As a reviewer,
OpenCode runs with the repo's own `opencode.json` ignored and edit, shell, subagent and web tools denied.

**Whose change it is (Claude Code, Codex).** tagteam records which files each of the session's own tool calls
changed (Write, Edit, `apply_patch`, Bash and the rest, subagents included). Every change in the repo is still reviewed, but
a finding can block only when its file was changed by this session's own calls and by nothing else since the
last review. A file that another session, your editor, or a process outside any tool call changed is reviewed
as a suggestion, marked `[not blocking: this file changed outside your own tool calls]`. A finding that names
no file blocks only when every changed file is the session's own. A run with no own file is non-blocking.
The session's own work that lands after a Stop, such as a background subagent's, is reviewed at the next
Stop, and writes by an `isolation: worktree` subagent are reviewed too. When tagteam can't vouch for the
record (a Bash call in a repo too large to snapshot, or hooks older than the installed package: run
`tagteam install`), every change counts as the session's own, as in other harnesses. Codex runs a new hook only
after you approve it, so until you approve tagteam's PreToolUse and PostToolUse hooks in Codex, every
Codex change counts as its own. `[ledger] attribute = false` in `~/.tagteam/config.toml` turns this off.

Three rules decide the kind of every other issue, in this order: a `blocker` always blocks, in any tier (a background
review's blocker blocks the next Stop as round 1, even if that turn changed nothing); an issue that was
already a suggestion stays one when it is re-checked; anything else takes the kind of the review that found
it. Once a blocking cycle is open, the reviews that re-check its fixes are blocking too, however small the
fix. The plan gate (Claude's `ExitPlanMode`) is always blocking.

Only one review of a session runs at a time. If a background review is still running when the next turn
ends, that turn waits for it, up to `review.deadline_s`. If it is still running then, the turn is not
reviewed (`■ not reviewed: earlier review still running`), and the next turn's review covers both turns'
changes.

To make every change blocking, set `blocking = { small = true }` under `[review]` in
`~/.tagteam/config.toml`. A repo's `.tagteam.toml` may switch a tier to blocking, never back.

## What you'll see

Reviewers read your change in a **throwaway checkout**, not your working tree, and are run with their own
read-only flags. They don't run the reviewed repo's own agent hooks or MCP servers: Claude loads only your
user settings, and the checkout carries a `.github/copilot/settings.local.json` that turns off Copilot's hooks
and the servers named in the repo's `.mcp.json` and `.github/mcp.json` (Copilot otherwise runs a trusted
repo's `.claude/settings.json`, `.github/hooks` and `.github/copilot/settings.json` hooks and starts its MCP
servers, even in a checkout of it). A repo whose `.github` is a symlink out of the checkout keeps both on.
If a reviewer writes in its own checkout, it is disabled and the turn's notice says so:
`▲ codex disabled: wrote outside read-only → tagteam doctor --clear` (a first write is re-tested on its own; a repeat within 7 days, or
a write during the re-test, stays off until `tagteam doctor --clear`, see [Self-healing](#self-healing)).
When the shared git config or hooks change during a review, nothing shows who changed them (another session
or you could have). The run stops, its results are discarded, no reviewer is disabled, and the next turn's
review covers the code this turn changed (the git config change itself is not reviewed):
`■ not reviewed: git config or hooks changed during review, see tagteam.log`. Your own edits during a
review only warn: `▲ your repo changed during review → see tagteam.log`.

Every surface answers two separate questions, each with its own symbols, never shared.

**Your code**, the review's result:

| Symbol | Color | Meaning                                                                                                  |
| ------ | ----- | -------------------------------------------------------------------------------------------------------- |
| `⟳`    | peach | Reviewers are checking this turn now                                                                     |
| `✓`    | mint  | The review found nothing that must be fixed, or an earlier block was settled (fixed, or changes reverted) |
| `●`    | blue  | Issues that don't block; the agent is told at its next prompt                                            |
| `✗`    | rose  | Issues to fix (`✗ Changes requested`), or still open after the last fix round (`✗ Unresolved`)            |

**tagteam itself**, a problem with the review rather than with your code:

| Symbol | Color | Meaning                                                                                                   |
| ------ | ----- | --------------------------------------------------------------------------------------------------------- |
| `▲`    | amber | Degraded: part of the turn wasn't reviewed (`▲ code/tests not reviewed: agy timed out (240s)`), or a standing problem such as a paused, disabled or logged-out reviewer, unapproved Codex hooks, or hook errors |
| `■`    | red   | Broken: nothing in the turn was reviewed (`■ not reviewed: opencode, agy timed out (240s)`), with the reason |

Coverage is judged per slot, an artifact kind and a lens (`code/correctness`, `code/tests`,
`design/design`, ...), out of the reviewer count `review.per_change` asks for. A reviewer that failed but whose
work a fallback finished is no problem. A reviewer that failed leaves its slot owed: the review point stays
put, and the next Stop routes that slot again, even when nothing changed since. A slot no listed reviewer
could take (`▲ code/tests not reviewed: no eligible reviewer (agy paused)`) is not retried. When you list fewer
reviewers than a change asks for, as with only Claude Code and Codex, the ones you have take the extra checks. A verdict closes a finding
only when it covered one of the finding's slots on the finding's file. A finding on a file the review didn't
look at stays open, and a blocker nobody re-checked still blocks the fix round when another reviewer did return
a verdict. When no reviewer returns one, the hook fails open as everywhere else (`■ not reviewed │ ✗ 1 open`):
the blocker stays open, a blocked plan keeps it for its next try in the same turn (plan findings reset at each new prompt, as before), and the next change re-checks it. Only a fully
covered verdict is remembered for the same diff.

Open issues carry over to the next prompt in the same session. A review that finds no blocking issues,
undoing the changes that raised them, or the last confirm review (`✗ Unresolved`) closes them. Until then,
any change in a later turn is reviewed against them, however small. A failed, skipped or interrupted review
leaves them open.
The author can also answer with a rebuttal and no edits; that is re-reviewed too.

In `tagteam watch` each agent's name is in its install color, and in the menu bar each name has a dot in
that color. Set `NO_COLOR=1` for plain text.

Commands:

```sh
tagteam watch      # live view for a spare terminal: problems, open issues, running reviews, history
tagteam status     # recent runs, per-reviewer counts, and this week's reviews and reported cost
tagteam config     # the effective config, and where each value came from (default, user, repo)
```

**Claude status line.** `install` wraps your existing Claude status line (yours still shows) and adds a
line under it with only what needs you now: `tagteam ✓`, `tagteam ⟳` while a review runs, or this session's
turn problem and open issues, `tagteam ■ not reviewed │ ✗ 2 open`. Counts, ages, reviewer names and standing
problems are in the menu bar. It updates every 2 seconds. `uninstall` restores your original.

**At the end of a turn**, Claude Code prints nothing when the review passes or only has suggestions (the
status line shows `✓` or `● N`). It prints one line only for a turn problem, with the reason:
`[tagteam] ▲ design not reviewed: agy timed out`. Agents without that status line (Codex) get a one-line
result too: `[tagteam] ✓ passed`.

Copilot, agy and OpenCode 2.x can't show tagteam anything at the end of a turn. There a turn problem, or a
hook that failed before it could review (a config error, a crash), raises a desktop notification instead
(`osascript` on macOS, `notify-send` on Linux when installed), at most one per agent session an hour. The
once-a-day notice of what needs you is only spent where an agent shows it; `tagteam doctor` names the items
no agent has shown yet.

**Menu bar (macOS).** With [SwiftBar](https://github.com/swiftbar/SwiftBar) installed
(`brew install --cask swiftbar`), `install` adds a menu bar item covering every agent, updated every second.
The detail lives here, out of the agents' way. The title is the sage two-person icon, then the worst problem
and the code state (`■ ✗ 2`, `⟳` while a review runs), or just the icon when all is well. The dropdown has
one short row per item, and only for what exists. In order:

1. Problems: each session's turn problem (from its latest run in the last day, naming the session), then
   standing ones (paused, disabled, needs you, hook approval, hook errors). Hover for the full text. Clicking
   one runs its fix (`tagteam doctor --clear` in a terminal, the log, or the run folder).
2. Open issues: the ones to fix, then suggestions, each with its file and line (macOS 14 or later). A row's
   submenu has the whole finding (location, severity, reviewers, session, claim, evidence, fix); past 5 in a
   section the rest go in a submenu.
3. Running reviews, with the time so far. The submenu has the round and each reviewer's progress.
4. Submenus for minor notes from the last verdict, recent reviews (hover for the full summary, click to open
   the run folder), and review counts today and this week, per author and reviewer.

If SwiftBar has no plugin folder yet, `install` uses `~/SwiftBar`. `install` also adds
`~/Applications/tagteam.app`, so typing "tagteam" in Spotlight brings the item back. Without SwiftBar, or on Linux, the menu bar is skipped;
`--no-menubar` skips it too and leaves an existing item as it is.

Run artifacts (the request, each reviewer's raw output, the verdict) are in `~/.tagteam/state/runs/<id>/`.
Errors go to `~/.tagteam/state/tagteam.log`. Set `TAGTEAM_HOME` to keep tagteam's data somewhere else.

## Optional agents

Copilot CLI, Antigravity (`agy`) and OpenCode work as authors and reviewers too, but `tagteam install` and
`tagteam doctor` leave them out until you use them. To add one:

```sh
tagteam install --all                                        # offers and wires every agent you have installed
tagteam install --reviewers codex,claude,agy                 # agy reviews; its own turns aren't
tagteam install --reviewers codex,claude,agy --authors claude,codex,agy    # agy's turns are reviewed too
```

The order of `reviewers.use` is main reviewer, then secondary. With `codex, claude, agy`, Claude Code and Codex
review each other, and `agy` joins only when a change needs two reviewers or one of them can't review. An agent
with tagteam's hooks, or in `reviewers.use`, counts as in use, so upgrading leaves an existing setup as it is.

## Configuration

Defaults work with no config beyond the reviewer list. Put your changes in `~/.tagteam/config.toml`.
`tagteam config` prints every key with its current value and source. Common keys:

| Key                                   | Default                                 | Meaning                                                                                                        |
| ------------------------------------- | --------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `reviewers.use`                       | none                                    | Agents that may review your code, in preference order. Set by `tagteam install`                                |
| `authors.review`                      | every agent                             | Whose turns get reviewed, once `tagteam install` wires them                                                    |
| `triggers.kinds`                      | `["code", "plan", "design"]`            | Which kinds of change start a review                                                                           |
| `triggers.min_changed_lines`          | `5`                                     | Smaller code changes are skipped in round 1                                                                    |
| `review.per_change`                   | `small=1, large=2, high_risk=2, docs=2` | Reviewers per change                                                                                           |
| `review.blocking`                     | `small=false`, others `true`            | Which tiers make the author wait (see [Blocking and non-blocking reviews](#blocking-and-non-blocking-reviews)) |
| `review.large_lines`                  | `150`                                   | A code change this big counts as large                                                                         |
| `review.block_at`                     | `major`                                 | Lowest severity that blocks (`blocker`, `major`, `minor`)                                                      |
| `review.min_confidence`               | `0.6`                                   | Findings below this confidence are dropped                                                                     |
| `review.deadline_s`                   | `240`                                   | Time budget for a review, in seconds; time spent preparing the checkouts comes out of it                       |
| `review.max_diff_chars`               | `60000`                                 | Total diff text sent to reviewers                                                                              |
| `review.ignore`                       | lockfiles, build output, minified files | Paths never sent for review                                                                                    |
| `reviewers.<agent>.model`             | claude `sonnet`; others the CLI default | Model each reviewer runs                                                                                       |
| `reviewers.agy.effort`                | `medium`                                | Thinking effort for `agy`                                                                                      |
| `reviewers.opencode.model`, `.effort` | OpenCode's default                      | `provider/model`, and the model's variant (e.g. `high`; needs a model)                                         |
| `limits.*`                            | see [Limits](#limits)                   | Loop stops                                                                                                     |
| `routing.mode`                        | `ordered`                               | `ordered` takes the first available agents from `reviewers.use`; `quota` is for personal plans (below)         |
| `classify.plan`, `.design`, `.risk`   | glob lists                              | Which paths count as plans, design docs, or high-risk code                                                     |
| `hooks.on_review`                     | `""` (off)                              | Shell command run after each review (below)                                                                    |

**Review notifications.** Set `hooks.on_review` to a shell command and tagteam starts it, detached, each
time a review is recorded, including skipped and interrupted ones. The command gets the run as JSON on
stdin, with two extra fields: `outcome` (`passed`, `blocked`, `resolved`, `unresolved`, `unreviewed`,
`failed`, `interrupted`, `suggestions`) and `summary` (the run's one-line result). The same two values are in
the environment as `TAGTEAM_OUTCOME` and `TAGTEAM_SUMMARY`. `TAGTEAM_PROBLEMS` holds the turn's tagteam
problems as `level:who:what` items joined by `;` (`degraded:code/tests:not reviewed: agy timed out (240s)`),
empty when there are none. `TAGTEAM_MODE` is `block` or `advise` (`advise`:
a background review), `TAGTEAM_AUTHOR` is the agent whose turn was reviewed, and `TAGTEAM_DEPTH` is set, so an
agent the command starts is not reviewed. tagteam never waits for the command, and a failure is only logged.
Only `~/.tagteam/config.toml` can set it. For example, a macOS notification when a background review finishes
for an agent that can't show it until your next prompt (every agent but Claude, whose status line shows it):

```toml
[hooks]
on_review = '[ "$TAGTEAM_MODE" = advise ] && [ "$TAGTEAM_AUTHOR" != claude ] && osascript -e "display notification \"$TAGTEAM_SUMMARY\" with title \"tagteam · $TAGTEAM_AUTHOR\""'
```

**Quota mode.** If you are on personal plans and want to stretch their usage limits, set
`routing.mode = "quota"`. Reviewer choice within `reviewers.use` then follows each agent's remaining
headroom, tier, and reserve floor (see `[routing.quota]` in `tagteam config`). `reviewers.use` is still a
hard filter: an agent not listed never reviews, in either mode.

Old-shape config files (`[agents.*]`, `[routing] small/large/…`, `[review] max_rounds`) still load; their
keys are mapped to the new ones, and `install`, `doctor` and `tagteam config` log a deprecation line. An old `enabled = true` never counts as
consent.

### A repo's own file

A repo can carry its own `<repo>/.tagteam.toml`. tagteam treats it as untrusted, because anyone who
commits to the repo, including the agent being reviewed in the middle of a turn, can edit it. So it may
only **add** scrutiny: it can never reduce what gets reviewed, how strictly, or how often, and it never
affects other repos. Only these keys are read, each in one direction, against your own config and the
defaults:

| Key                                                         | A repo file may...                                               |
| ----------------------------------------------------------- | ---------------------------------------------------------------- |
| `authors.review`, `triggers.kinds`                          | add entries, not remove them                                     |
| `triggers.min_changed_lines`                                | lower it                                                         |
| `review.block_at`                                           | make it stricter (block on more severities, for example `minor`) |
| `review.min_confidence`                                     | lower it                                                         |
| `review.per_change.small`, `.large`, `.high_risk`, `.docs`  | raise them (more reviewers per change)                           |
| `review.blocking.small`, `.large`, `.high_risk`, `.docs`    | switch them to `true` (make that tier blocking)                  |
| `review.large_lines`                                        | lower it (minimum 1)                                             |
| `classify.risk`                                             | add patterns                                                     |
| `limits.max_rounds_per_turn`, `limits.max_reviews_per_hour` | lower them (minimum 1)                                           |

Every other key in a repo file is ignored, and so is a value that moves the other way. That includes
`review.ignore` (adding patterns would hide code from review; your own list still applies),
`review.deadline_s`, `review.max_diff_chars`, `classify.plan`, `classify.design`, `limits.cooldown_min`,
`[reviewers]`, models, `[routing]` and `[hooks]`: which vendors see your code, and what runs on your
machine, is your choice, not a cloned repo's.
Each ignored key is listed in `tagteam.log` under `repo config ignored`.

`.tagteam.toml` can't turn reviews off, but two switches outside it do. A `<repo>/.tagteam-off` file turns
tagteam off for that repo, whoever created it: you, a commit you pulled, or an agent with shell access.
`TAGTEAM=off` in an agent's environment turns it off for that session.

## Limits

Nothing can review in an endless loop. Each stop is enforced in code and logged when it fires. The
defaults:

| Stop                            | Default                            | What happens                                                                                                                                                                                                                                                                                                                                                                                                               |
| ------------------------------- | ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Reviewers don't trigger reviews | always                             | Reviewer processes carry `TAGTEAM_DEPTH`; hooks inside them do nothing                                                                                                                                                                                                                                                                                                                                                     |
| Rounds per turn                 | `limits.max_rounds_per_turn = 2`   | After two blocking rounds, one last confirm review runs in the background (it cannot block); then the turn is always allowed                                                                                                                                                                                                                                                                                               |
| Reviews per hour                | `limits.max_reviews_per_hour = 30` | Across all sessions and agents; past it you see `review limit reached (30 per hour)` and turns are allowed unreviewed. A crashed run still counts                                                                                                                                                                                                                                                                          |
| No repeat reviews               | always                             | A diff already approved is not reviewed again; a diff already blocked gets the same block re-issued without spending a review                                                                                                                                                                                                                                                                                              |
| One review at a time            | always                             | A second trigger in the same session waits for the running review, up to `review.deadline_s`; past that, the turn is allowed with `■ not reviewed: earlier review still running` and the next review covers it                                                                                                                                                                                                             |
| Hook time budget                | `review.deadline_s = 240`          | Reviewers get what is left of `deadline_s` after setup (snapshots, checkouts). If setup alone takes over `min(60, deadline_s / 2)` seconds, the turn is allowed with `■ not reviewed: repo too slow to sandbox, see tagteam.log`. The Stop hook timeout is `2 × deadline_s + 60`: one wait, then one review. A background review that overstays `deadline_s` by two minutes is stopped and shows as `■ not reviewed: stopped before reviewers finished` |
| Failure breaker                 | `limits.cooldown_min = 15`         | A reviewer that errors twice in a row is paused for 15 minutes; if all are paused, the turn is allowed with `■ not reviewed: no eligible reviewer (… paused)`. `tagteam doctor` shows paused reviewers and `tagteam doctor --clear` resumes them. A reviewer that keeps failing is also demoted, see [Self-healing](#self-healing)                                                                                                                                                                                                            |

If tagteam's own state files can't be read or written, it skips the review and says
`■ not reviewed: state error, see tagteam.log` rather than risk going past a limit.

There is no dollar cap. `tagteam status`, `watch` and the menu bar show this week's reviews per reviewer
and the cost the agents reported (`~$1.84 reported; 3 reviews didn't report cost`).

## Doctor

```sh
tagteam doctor             # read-only check, one line per agent
tagteam doctor --probe     # also runs one tiny real review per listed reviewer (this uses their quota)
tagteam doctor --clear     # re-enable reviewers disabled for writing, resume paused ones, then check
tagteam doctor --fix       # run one self-healing pass now (may probe reviewers), then check
```

For each agent it shows whether it is installed, whether its hooks are present and point at a tagteam
that still exists, whether it is a listed reviewer (and its place in the order), whether it was disabled
for writing outside its read-only checkout or is paused after failures (with the minutes left), and, for
Codex, whether the `/hooks` approval is missing or stale. It does not check whether an agent is logged
in, because tagteam can't tell offline; `--probe` runs a real review, which needs a working login. If
tagteam's own list of disabled or paused reviewers can't be read, no reviewer runs until
`tagteam doctor --clear` resets it, and doctor says so. A reviewer whose health isn't ok shows `▲` (or `■`
when it can't review) with the reason instead of `✓`, and tagteam's other problems (hook errors, an
unreadable safety list, a config error) follow on their own lines. It exits 0 when everything it checked is
healthy and 1 otherwise, including when an item needs you or Codex's hooks are unapproved or stale, and
prints the fix in plain words.

## Self-healing

tagteam fixes most reviewer trouble itself and only tells you about what it can't.

**What it fixes on its own**

- **Demotion.** A reviewer is demoted when 3 of its last 4 calls failed and the latest one failed. A demoted
  reviewer is tried after the healthy ones. Any success clears it, but a probe pass keeps the probe backoff
  until a real review succeeds, so a reviewer that keeps failing real work isn't probed every 15 minutes.
- **Fallback.** If a reviewer fails fast and at least 90 seconds of the deadline remain, the next listed
  reviewer (a healthy one first, a demoted one if none is healthy) starts at once in its own checkout, while
  the others are still running. The run shows `codex (for agy)`.
- **Probing.** A small background job, started by hooks at most every 15 minutes, probes demoted reviewers
  with backoff from 15 minutes up to 6 hours: at most 2 probes per run, and at most 4 Copilot probes a day.
- **Re-enabling after a write.** A reviewer disabled for writing (outside its checkout, or to files inside it)
  is re-tested in a throwaway worktree of the repo where it happened, with write traps added. It comes back
  only after a valid review with no writes. A second write within 7 days, or a write during the re-test, latches it off:
  only `tagteam doctor --clear` re-enables it then.
- **Cleanup.** Run folders older than 30 days and stale sandbox worktrees are removed.

**What it flags for you.** Only things you have to fix: a reviewer's CLI is missing or logged out, a latched
write breaker, a disabled reviewer whose repo no longer exists, stale hooks, or an author with no reviewer.
These show as `▲` problems in the menu bar title and dropdown, in `tagteam watch` and `tagteam doctor`, and in
the notice at the end of a turn when there is one (each issue at most once a day). `tagteam watch` also lists
recent self-healing events. Everything else is handled quietly.

`tagteam doctor` shows each reviewer's health. `tagteam doctor --fix` runs one pass now instead of waiting.
State is in `~/.tagteam/state/`: `health.json`, `heal.jsonl` and `probes.jsonl` (all advisory), and
`trips.json` (the write history, read fail-closed).

## Upgrading

**tagteam itself:** run the install command above again with the new tag and `--reinstall`. The
hooks call the stable `tagteam` path, so they need no rewrite. Afterwards `tagteam doctor` shows anything
that needs attention. Coming from a version without background reviews, run `tagteam install` once more:
it raises the Stop hook timeout so a turn can wait for a background review (and in Codex,
re-approve its hooks if `tagteam doctor` says so). With OpenCode, run `tagteam install` again to refresh its
plugin, then restart OpenCode: the new plugin reports its OpenCode version, and until it does, tagteam sends
that agent's notices to the desktop (`tagteam doctor` flags the old plugin).

**From an older checkout-based install** (hooks that run `<repo>/bin/tagteam`):

```sh
cd path/to/tagteam
uv tool install -e .       # editable: the hooks now run this working copy
tagteam install            # rewrites the old hook entries and asks you to confirm reviewers
tagteam doctor
```

- `install` finds the old entries by their tag, whatever path they point to. Before rewriting each agent's
  entries it runs that agent's bundled sample payload through the new command; if that check fails, the old
  entries stay and `install` says which agent and why.
- **Reviews pause until you confirm reviewers.** An old config's `enabled` flags are never read as consent. The
  prompt preselects the agents you had enabled; type their numbers to keep them. Until then turns show
  `■ not reviewed: no reviewers configured → tagteam install`.
- If you have a `~/.tagteam/config.toml` from before, your routing doesn't change: when it has no
  `routing.mode`, `install` writes `mode = "quota"` (with the bundled agent table and any `[agents.*]`
  tuning you had), so reviewers are still picked by usage headroom. Set `routing.mode = "ordered"` to use
  your list order instead. Without that file there is nothing to keep, so you get `ordered` routing, as
  new installs do. `tagteam config` shows which mode you have.
- Re-approve the Codex hooks in `/hooks` if `doctor` asks.

## Uninstall

```sh
tagteam uninstall          # removes only tagteam's hook entries, restores your status line,
                           # and removes the menu bar plugin and launcher it added
uv tool uninstall tagteam
```

`~/.tagteam` (config, run history, logs) is left in place; delete it if you want it gone. Your agents'
own settings are otherwise untouched, and the backups `install` made are still next to them.

## Feedback

Claude Code and Codex get the most testing, since they're the agents I use day to day. If hooks don't
fire, the display looks wrong on another agent, or a supported agent is missing, please open an issue.
Keep an eye on review sessions at first, especially if a blocking review runs for a long time.

## Development

```sh
python3 -m unittest discover -s tests -t .     # needs Python 3.11+; tests never touch real agent config
bash scripts/clean_install_test.sh             # installs HEAD into a throwaway HOME and checks the lifecycle
```

The clean-install script sets `TAGTEAM_NO_MACOS_EXTRAS=1`, which makes `install` and `uninstall` leave
SwiftBar, the launcher and the Claude status line alone. On Linux you can run it in a container:
`docker run --rm -v "$PWD":/src -w /src python:3.12 bash scripts/clean_install_test.sh`.
