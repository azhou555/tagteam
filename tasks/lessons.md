
## Tests must isolate every real location, including ones read from the OS
- What happened: Install tests patched config file paths but not the SwiftBar folder, which install.py reads
  via `defaults read`. Each test run's `uninstall()` deleted the user's real menu bar plugin.
- Rule: any test that calls install/uninstall must patch every location those functions can resolve
  (constants *and* lookups like `defaults`, `which`, `~`). After adding a new install target, grep tests for
  `install.uninstall()` and check each one is isolated from it. Verify by running the suite with the real
  artifact present and checking it survives.

## Run the suite only with the documented command, and make any other way fail closed
- What happened (2026-10-28): I ran `python3 -m unittest -q` instead of `python3 -m unittest discover -s tests -t .`.
  Plain discovery imports `tagteam.harnesses` from the repo root before `tests/helpers.py` sets TAGTEAM_HOME,
  so `state.HOME` pointed at the real ~/.tagteam: the run replaced the user's config.toml (reviewers.use lost)
  and wrote fake runs, a fake disabled reviewer and a fake session into the live state.
- Rule: run tests only with the command in README "Development". A suite failure count far off the last
  baseline means the run itself is wrong: stop and find out why before running anything else.
- Encoded: tests/__init__.py raises if `tagteam.state` was imported before the tests, so the wrong command
  fails before any test writes.

## A mutation check must show it ran the tests before its result counts
- What happened (2026-10-28): I put two test names in `T="a b"` and ran `python3 -m unittest $T` in zsh.
  zsh doesn't word-split unquoted variables, so unittest got one bogus name and every run, the unmutated
  baseline included, reported `FAILED (errors=1)`. I first read that as "every mutation caught".
- Rule: run the unmutated baseline first and require OK; a mutation counts as caught only if it turns that OK
  into a *failure* (not an import/loader error), and the test count matches the baseline. Pass test names
  literally, not through a shell variable.
- Also (2026-10-28): mutate a scratch copy (`git worktree add` or `cp -r`), never the working tree. tagteam's own
  Stop hook reviewed the tree mid-run, saw a deliberately broken line, and raised a false blocker.

## Label a sample before tuning a reviewer for noise
- What happened (2026-11-03): high block rate and ~0.99 confidence looked like noise, so I tightened the rubric.
  The user labeled 14/15 past blocking findings real; the stricter rubric dropped real bugs.
- Rule: before changing review prompts to cut false positives, get a labeled sample (scripts/rubric_eval.py
  writes labels.md) and measure recall on real findings, not just block rate.

## Project docs are Markdown in the repo, not published pages
- What happened (2026-11-20): I wrote the attribution redesign as a published HTML artifact in the scratchpad.
  It was deleted, and the user said to keep docs in .md files.
- Rule: design notes and proposals go in `docs/*.md` (or `DESIGN.md`) in the repo, using mermaid for diagrams.
  Don't make an HTML page unless asked.

## A suggestion that comes back reworded is one theme: fix it whole or say why once
- What happened (2026-11-28): reviewers raised "resuming the eval can mix results" five times across five rounds
  (lines 152, 154, 157, 177, 145), each worded differently. I declined it twice; tagteam's dedupe saw each
  rewording as new because the line had moved, and the user saw issues "unresolved after fix rounds".
- Rule: when a declined suggestion returns in a new form, treat the family as one finding. Fix its root (here: a
  manifest pinning inputs plus atomic writes, ~25 lines) rather than the instance, or, if declining, name the
  whole family and the reason in one reply so the next round can drop it.
