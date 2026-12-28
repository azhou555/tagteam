import contextlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from unittest import mock

from tests.helpers import CFG, REAL_DETACH, ROOT, HookRig, finding, sh, state, use_toml, write_user_config, shown

from tagteam import adapters, cli, core, limits, live, quota, runner, sandbox, verdict

BUG = finding(file="feature.py", line=1, claim="the loop skips the last item")


def res(*findings):
    return {"copilot": {"findings": list(findings)}}


class Gates(unittest.TestCase):
    CARRIED = [{**finding(claim="cache key ignores the locale"), "reviewers": ["copilot"], "gate": "advise"}]

    def gates(self, findings, mode="block", carried=()):
        action, issues, advisory = verdict.decide(res(*findings), CFG, 1, mode, carried)
        return action, [(f["severity"], f["gate"]) for f in issues], len(advisory)

    def test_a_non_blocking_review_suggests_and_a_blocker_still_blocks(self):
        self.assertEqual(self.gates([finding(), finding("nit", line=90)], "advise"), ("allow", [("major", "advise")], 1))
        self.assertEqual(self.gates([finding("blocker")], "advise"), ("block", [("blocker", "block")], 0))

    def test_a_rechecked_suggestion_stays_one_unless_it_is_now_a_blocker(self):
        again = finding(claim="Cache key ignores the locale", line=11)
        self.assertEqual(self.gates([again], "block", self.CARRIED), ("allow", [("major", "advise")], 0))
        self.assertEqual(self.gates([{**again, "severity": "blocker"}], "block", self.CARRIED),
                         ("block", [("blocker", "block")], 0))

    def test_a_new_issue_in_a_blocking_review_blocks_beside_a_carried_suggestion(self):
        new = finding(claim="writes the file before validating it", line=40)
        again = finding(claim="cache key ignores the locale")
        self.assertEqual(self.gates([again, new], "block", self.CARRIED),
                         ("block", [("major", "advise"), ("major", "block")], 0))

    def test_the_message_says_which_kind(self):
        _, issues, _ = verdict.decide(res(finding(claim="cache key ignores the locale"),
                                          finding(claim="writes the file before validating it", line=40)),
                                      CFG, 1, "block", self.CARRIED)
        note = {**finding("minor", claim="the name shadows a builtin", line=3), "reviewers": ["agy"]}
        msg = verdict.message({"copilot": [{"lens": "correctness"}], "agy": [{"lens": "tests"}]}, issues,
                              [note] * 9, 1, 2, ["agy"])
        self.assertEqual(msg.splitlines()[:12], [
            "[tagteam] ✗ 1 to fix (copilot · round 1/2). Disagree? Say why; reviewers read your reply.", "",
            "1. [major] a.py:40: writes the file before validating it  (copilot)", "   Evidence: e", "   Fix: f", "",
            "Not blocking; fix when convenient:",
            "1. [major] a.py:10: cache key ignores the locale  (copilot)", "   Evidence: e", "   Fix: f", "",
            "Minor notes (optional):"])
        self.assertEqual(msg.count("[minor] a.py:3: the name shadows a builtin  (agy)\n   Evidence: e\n   Fix: f"), 9)
        self.assertTrue(msg.endswith("\n\n" + verdict.CLOSE))     # the author's answer to the user comes last


class Flow(HookRig, unittest.TestCase):
    def setUp(self):
        self.rig(use_toml(["copilot"]))

    def tearDown(self):
        self.unrig()

    def start(self):
        self.run_hook("claude", "x", self.claude("UserPromptSubmit", prompt="add feature"))

    def stop(self, results=None):
        with mock.patch.object(runner, "run_all", self.fake_run_all(results or {})):
            return self.run_hook("claude", "x", self.claude("Stop", last_assistant_message="done"))

    def write(self, name, n=20):
        pathlib.Path(self.repo, name).write_text("a = 1\n" * n)

    def seg(self):
        return shown()

    def hold_lock(self, secs):
        """Another review of this session, running for `secs`."""
        held = threading.Event()

        def run():
            with limits.session_lock("claude", "sess1"):
                held.set()
                time.sleep(secs)
        threading.Thread(target=run, daemon=True).start()
        held.wait()

    def test_the_next_stop_waits_for_a_running_review(self):
        self.start()
        self.write("feature.py")
        t0 = time.monotonic()
        self.hold_lock(0.6)
        self.assertEqual(self.stop(), {})                    # a pass is silent in Claude Code
        self.assertGreaterEqual(time.monotonic() - t0, 0.6)
        self.assertEqual(len(self.calls), 1)

    def test_at_the_deadline_it_is_not_reviewed_and_the_next_review_covers_both_turns(self):
        self.start()
        self.write("one.py")
        write_user_config("review.deadline_s = 1\n" + use_toml(["copilot"]))
        self.hold_lock(3)
        out = self.stop()
        self.assertEqual((out["systemMessage"], self.calls), ("[tagteam] ■ not reviewed: earlier review still running", []))
        self.assertIn("■ Not reviewed: earlier review still running", self.seg())
        time.sleep(2.2)
        write_user_config(use_toml(["copilot"]))
        self.start()
        self.write("two.py")
        self.stop()
        prompt = next(iter(self.calls[-1].values()))
        self.assertEqual(("one.py" in prompt, "two.py" in prompt), (True, True))
        self.start()
        self.write("three.py")
        self.stop()
        prompt = next(iter(self.calls[-1].values()))
        self.assertEqual(("two.py" in prompt, "three.py" in prompt), (False, True))   # pending is used once


class Background(HookRig, unittest.TestCase):
    """Small changes don't block by default: the review runs detached and its findings arrive later."""

    def setUp(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        quiet = warnings.catch_warnings()                # a detached review is never waited on, by design
        quiet.__enter__()
        warnings.simplefilter("ignore", ResourceWarning)
        self.addCleanup(quiet.__exit__, None, None, None)
        self.n = 0

    def tearDown(self):
        self.unrig()

    def event(self, agent, name, **kw):
        codex = {"transcript_path": "/Users/u/.codex/sessions/x.jsonl"} if agent == "codex" else {}
        return self.run_hook(agent, "x", self.claude(name, **kw, **codex))

    def start(self, prompt="add feature", agent="claude"):
        return self.event(agent, "UserPromptSubmit", prompt=prompt)

    def stop(self, *findings, lines=20, change=True, runner_fn=None, name="feature.py", agent="claude"):
        if change:
            self.n += 1
            pathlib.Path(self.repo, name).write_text(f"a = {self.n}\n" * lines)
        fake = runner_fn or self.fake_run_all({"copilot": {"verdict": "approve", "summary": "", "findings": list(findings)}})
        with mock.patch.object(runner, "run_all", fake):
            return self.event(agent, "Stop", last_assistant_message="done")

    def session(self):
        return state.read_json(state.path("sessions", "claude-sess1.json"))

    def open_issues(self):
        return [(f["claim"], f["severity"], f["gate"]) for f in self.session()["prior"]]

    def seg(self):
        return shown()

    def test_a_small_change_ends_the_turn_at_once_and_its_findings_become_suggestions(self):
        self.start()
        self.assertEqual(self.stop(BUG), {})
        self.assertEqual(self.open_issues(), [("the loop skips the last item", "major", "advise")])
        self.assertIn("● Suggestions: 1 issue, not blocking", self.seg())
        self.assertEqual(live.segment("claude", "sess1"), "tagteam ● 1")
        run = state.read_jsonl(state.path("runs.jsonl"))[-1]
        self.assertEqual((run["mode"], run["action"], run["blocking"], run["suggestions"]), ("advise", "allow", 0, 1))
        self.assertEqual((self.session()["round"], self.session()["owed"]), (0, None))   # no round spent

    def test_without_a_status_line_the_result_shows_once_at_the_next_prompt(self):
        self.start(agent="codex")
        self.assertEqual(self.stop(agent="codex"), {"systemMessage": core.BACKGROUND_NEXT})
        shown = self.start(agent="codex")
        self.assertEqual(list(shown), ["systemMessage"])
        self.assertEqual(shown["systemMessage"], "[tagteam] ✓ passed")
        self.assertEqual(self.start(agent="codex"), {})                      # once
        self.start(agent="codex")
        self.stop(BUG, agent="codex")
        shown = self.start(agent="codex")                                     # suggestions: the model and the user
        self.assertIn("● 1 open suggestion, not blocking", shown["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(shown["systemMessage"], "[tagteam] ● 1 suggestion")

    def test_a_background_blocker_blocks_the_next_stop_instead_of_a_notice(self):
        self.start(agent="codex")
        self.stop({**BUG, "severity": "blocker"}, agent="codex")
        self.assertNotIn("systemMessage", self.start(agent="codex"))

    def test_claude_keeps_the_status_line_and_gets_no_prompt_notice(self):
        self.start()
        self.stop()
        self.assertEqual(self.start(), {})

    def test_a_suggestion_is_rechecked_only_by_a_review_of_its_own_file(self):
        self.start()
        self.stop(BUG)
        self.start()
        self.stop(name="other.py")                           # unrelated change, reviewer reports nothing
        self.assertEqual(("skips the last item" in next(iter(self.calls[-1].values())), self.open_issues()),
                         (False, [("the loop skips the last item", "major", "advise")]))
        self.start()
        self.stop()                                          # feature.py changed and nothing re-reported: fixed
        self.assertEqual(("skips the last item" in next(iter(self.calls[-1].values())), self.open_issues()),
                         (True, []))

    def test_the_confirm_round_closes_the_blocking_cycle_not_an_untouched_suggestion(self):
        self.start()
        self.stop(BUG)
        self.start()
        other = finding(file="other.py", line=1, claim="the cache never expires")
        for i in range(2):                                           # rounds 1 and 2 block
            self.assertEqual(self.stop(other, lines=200 + i, name="other.py").get("decision"), "block")
        # round 3 is the confirm: it can't block, so the author doesn't wait for it
        self.assertEqual(self.stop(other, lines=202, name="other.py"), {})
        # what the confirm still found stays open as a suggestion, beside the untouched one
        self.assertEqual(sorted(self.open_issues()), [("the cache never expires", "major", "advise"),
                                                      ("the loop skips the last item", "major", "advise")])
        run = state.read_jsonl(state.path("runs.jsonl"))[-1]
        self.assertEqual((run["round"], run["confirm"], run["action"], run["blocking"]), (3, True, "allow", 1))
        self.assertEqual((self.session()["round"], self.session()["owed"]), (3, None))
        self.assertEqual(self.stop(other, lines=203, name="other.py"), {})   # the cycle is over for this turn

    def test_no_background_run_when_it_could_not_review_or_start(self):
        self.start()
        write_user_config(use_toml([]))
        self.assertEqual(self.stop(BUG), {"systemMessage": "[tagteam] ■ not reviewed: no reviewers configured → tagteam install"})
        write_user_config(use_toml(["copilot"]))
        with mock.patch.object(core, "_detach", side_effect=OSError("fork failed")):
            out = self.stop(BUG)
        self.assertEqual(out, {})                            # reviewed in the foreground instead, silently
        self.assertIn("● Suggestions: 1 issue, not blocking", self.seg())
        self.assertEqual((len(self.calls), list(state.path("jobs", "x").parent.iterdir())), (1, []))

    def test_the_next_prompt_gets_open_suggestions_as_context(self):
        self.start()
        self.stop(BUG)
        context = ("[tagteam] ● 1 open suggestion, not blocking; fix when convenient:\n"
                   "1. [major] feature.py:1: the loop skips the last item  (copilot)\n   Evidence: e\n   Fix: f\n"
                   "To decline one, run `tagteam dismiss <file:line> --session claude-sess1 --reason \"...\"`; reviewers see the reason.")
        self.assertEqual(self.start("next"), {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                                     "additionalContext": context}})
        sent = {"action": "context", "message": context}
        self.assertEqual({a: json.loads(adapters.encode(a, "turn-start", sent)) for a in ("codex", "copilot", "agy")},
                         {"codex": {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": context}},
                          "copilot": {}, "agy": {}})
        self.assertEqual(self.start("again"), {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                         "additionalContext": "[tagteam] ● 1 open suggestion (feature.py:1), not blocking; details sent "
                                              "earlier."}})        # sent whole once, then one line
        self.stop(lines=19)                                  # fixed: re-checked in the background, nothing left
        self.assertEqual(self.start("after"), {})

    def test_a_new_or_demoted_suggestion_is_sent_whole_beside_the_one_line_rest(self):
        self.start()
        self.stop(BUG)
        self.start("seen")                                   # BUG sent whole
        other = {**BUG, "file": "other.py", "claim": "the cache never expires"}
        self.stop(other, name="other.py")
        context = self.start("next")["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context.splitlines(), [
            "[tagteam] ● 2 open suggestions, not blocking; fix when convenient:",
            "1. [major] other.py:1: the cache never expires  (copilot)", "   Evidence: e", "   Fix: f",
            "Also open, sent earlier: feature.py:1", "To decline one, run `tagteam dismiss <file:line> --session claude-sess1 --reason \"...\"`; reviewers see the reason."])

    def test_suggestions_in_a_block_message_count_as_sent(self):
        self.start()
        self.stop(BUG)                                       # a suggestion, not shown to the author yet
        out = self.stop({**BUG, "severity": "blocker", "claim": "crashes on empty input", "line": 9}, BUG, lines=200)
        self.assertEqual(out["decision"], "block")
        self.assertIn("the loop skips the last item", out["reason"])
        self.assertEqual(self.start("next")["hookSpecificOutput"]["additionalContext"],
                         "[tagteam] ● 1 open suggestion (feature.py:1), not blocking; details sent earlier.")

    def test_the_plan_gate_always_blocks(self):
        write_user_config("review.blocking.docs = false\n" + use_toml(["copilot"]))
        self.start()
        issue = finding("major", file="(proposed plan)", line=None, claim="step three has no rollback")
        with mock.patch.object(runner, "run_all", self.fake_run_all({"copilot": {"findings": [issue]}})):
            out = self.run_hook("claude", "x", self.claude("PreToolUse", tool_name="ExitPlanMode",
                                                           tool_input={"plan": "1. a\n2. b\n"}))
        self.assertEqual((out["hookSpecificOutput"]["permissionDecision"], self.detached), ("deny", []))

    def test_a_running_background_review_neither_delays_nor_skips_the_plan_gate(self):
        write_user_config(use_toml(["copilot"]))
        self.start()
        issue = finding("major", file="(proposed plan)", line=None, claim="step three has no rollback")
        with limits.session_lock("claude", "sess1") as (lock, _), \
                mock.patch.object(runner, "run_all", self.fake_run_all({"copilot": {"findings": [issue]}})):
            t0 = time.monotonic()
            out = self.run_hook("claude", "x", self.claude("PreToolUse", tool_name="ExitPlanMode",
                                                           tool_input={"plan": "1. a\n2. b\n"}))
            waited = time.monotonic() - t0
        self.assertEqual((lock, out["hookSpecificOutput"]["permissionDecision"], waited < 5), ("held", "deny", True))

    def test_a_large_change_still_blocks(self):
        self.start()
        out = self.stop(BUG, lines=200)
        self.assertEqual((out["decision"], self.detached), ("block", []))
        self.assertEqual(self.open_issues(), [("the loop skips the last item", "major", "block")])

    def test_a_rechecked_suggestion_does_not_block_a_large_change_until_it_is_a_blocker(self):
        self.start()
        self.stop(BUG)
        self.start()
        out = self.stop(BUG, lines=200)
        self.assertEqual((out.get("decision"), self.detached[1:]), (None, []))     # a blocking review, and it allowed
        self.assertIn("● Suggestions: 1 issue, not blocking", self.seg())
        self.assertEqual(self.open_issues(), [("the loop skips the last item", "major", "advise")])
        self.start()
        out = self.stop({**BUG, "severity": "blocker"}, lines=200)
        self.assertEqual(out["decision"], "block")
        self.assertEqual(self.open_issues(), [("the loop skips the last item", "blocker", "block")])

    def test_a_blocker_from_a_background_review_blocks_the_next_stop(self):
        self.start()
        self.assertEqual(self.stop({**BUG, "severity": "blocker"}), {})
        self.assertIn("✗ Changes requested: 1 issue to fix (round 1/2)", self.seg())
        self.start("something else")
        out = self.stop(change=False)
        self.assertEqual(out["decision"], "block")
        self.assertIn("1. [blocker] feature.py:1: the loop skips the last item  (copilot)", out["reason"])
        self.assertEqual((len(self.calls), self.session()["round"], self.session()["owed"]), (1, 1, None))
        self.assertIn("✗ Changes requested: 1 issue to fix (round 1/2)", self.seg())
        out = self.stop()                                    # the fix: a blocking round 2, not a background one
        self.assertEqual((out.get("decision"), len(self.calls), len(self.detached)), (None, 2, 1))
        self.assertIn("the loop skips the last item", next(iter(self.calls[-1].values())))
        self.assertIn("✓ Issues resolved: all 1 fixed and re-checked", self.seg())

    def test_a_review_finishing_after_the_next_turn_started_lands_in_that_turn(self):
        self.run_detached = False
        self.start()
        self.stop({**BUG, "severity": "blocker"})
        self.start("next request")
        before = self.session()
        with mock.patch.object(runner, "run_all", self.fake_run_all({"copilot": {"findings": [{**BUG, "severity": "blocker"}]}})):
            core.background(self.detached[-1])
        after = self.session()
        rest = lambda d: {k: v for k, v in d.items() if k not in ("prior", "carried", "owed")}  # noqa: E731
        self.assertEqual(rest(after), rest(before))
        self.assertEqual((after["prompt"], after["round"], after["carried"]), ("next request", 0, True))
        self.assertEqual(self.open_issues(), [("the loop skips the last item", "blocker", "block")])
        self.assertIn("the loop skips the last item", after["owed"])
        self.assertEqual(self.stop(change=False)["decision"], "block")
        self.assertFalse(pathlib.Path(self.detached[-1]).exists())

    def test_the_author_working_on_during_a_background_review_disables_nobody(self):
        self.run_detached = False
        self.start()
        self.stop()
        self.start("next request")
        real, sandbox_saw = self.fake_run_all({}), []

        def busy_author(jobs, cfg, cwd, *a, **kw):
            work = pathlib.Path(cwd["copilot"])
            sandbox_saw.append((work.joinpath("feature.py").read_text()[:5], work.joinpath("next.py").exists()))
            pathlib.Path(self.repo, "feature.py").write_text("changed again\n")
            sh(self.repo, "git", "add", "-A")
            sh(self.repo, "git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "next")
            return real(jobs, cfg, cwd, *a, **kw)
        pathlib.Path(self.repo, "next.py").write_text("b = 2\n" * 20)    # before the review starts
        with mock.patch.object(runner, "run_all", busy_author):
            core.background(self.detached[-1])
        run = state.read_jsonl(state.path("runs.jsonl"))[-1]
        self.assertEqual((limits.disabled(), "real_repo_changed" in run, run["mode"]), ({}, False, "advise"))
        self.assertEqual(sandbox_saw, [("a = 1", False)])    # the tree the turn ended with, not later edits

    def test_a_background_review_with_no_sandbox_does_not_run(self):
        self.start()
        with mock.patch.object(sandbox, "_worktree", side_effect=OSError("no worktrees here")):
            self.assertEqual(self.stop(BUG), {})
        self.assertEqual(self.calls, [])
        self.assertIn("■ Not reviewed: no sandbox for a background review, see tagteam.log", self.seg())

    def test_a_killed_background_review_is_recorded_interrupted(self):
        self.run_detached = False
        self.start()
        self.stop()
        code = ("import os, signal, sys; sys.path.insert(0, sys.argv[1]); from unittest import mock; "
                "from tagteam import core, harnesses, runner; "
                "mock.patch.object(harnesses, 'detected', return_value=['claude', 'copilot']).start(); "
                "mock.patch.object(runner, 'run_all', lambda *a, **k: os.kill(os.getpid(), signal.SIGKILL)).start(); "
                "core.background(sys.argv[2])")
        self.assertEqual(subprocess.run([sys.executable, "-c", code, str(ROOT), self.detached[-1]]).returncode, -9)
        self.assertIn("■ Review interrupted: stopped before reviewers finished", self.seg())
        self.assertEqual(state.read_jsonl(state.path("runs.jsonl"))[-1]["mode"], "advise")

    def test_the_detached_child_keeps_the_session_lock_until_it_exits(self):
        with limits.session_lock("claude", "sess1") as (lock, fd):
            REAL_DETACH([sys.executable, "-c", "import time; time.sleep(1.5)"], fd)
        with limits.session_lock("claude", "sess1") as (lock, _):
            self.assertEqual(lock, limits.BUSY)                # the hook is gone; its child still holds the lock
        with limits.session_lock("claude", "sess1", wait=10) as (lock, _):
            self.assertEqual(lock, limits.HELD)

    def test_a_real_detached_review_holds_the_session_until_it_writes_back(self):
        """End to end through `python -m tagteam background`, with a slow stand-in copilot CLI on PATH."""
        bin_dir = tempfile.mkdtemp()
        out = json.dumps({"verdict": "changes_requested", "summary": "", "findings": [BUG]})
        pathlib.Path(bin_dir, "copilot").write_text(f"#!/bin/sh\nsleep 2\ncat <<'EOF'\n{out}\nEOF\n")
        os.chmod(pathlib.Path(bin_dir, "copilot"), 0o755)
        self.start()
        with mock.patch.dict(os.environ, {"PATH": bin_dir + os.pathsep + os.environ["PATH"]}), \
                mock.patch.object(core, "_detach", REAL_DETACH):
            self.assertEqual(self.stop(), {})
            self.start("next")
            self.assertEqual(self.session()["prior"], [])            # the child is still reviewing
            self.stop(lines=200)                                      # waits for it, then reviews in the foreground
        self.assertIn("the loop skips the last item", next(iter(self.calls[-1].values())))
        runs = state.read_jsonl(state.path("runs.jsonl"))
        self.assertEqual([(r["mode"], r["reviewers"], r["suggestions"]) for r in runs],
                         [("advise", ["copilot"], 1), ("block", ["copilot"], 0)])
        self.assertEqual(self.session()["prior"], [])


class Surfaces(unittest.TestCase):
    """Every surface tells a review the author waits for from one it doesn't."""

    def run_rec(self, **kw):
        return {"ts": time.time(), "run_id": "x", "author": "claude", "session_id": "s", "tag": "turn", "round": 1,
                "max_rounds": 2, "prior": 0, "confirm": False, "mode": "advise", "reviewers": ["copilot"],
                "action": "allow", "blocking": 0, "suggestions": 2, "advisory": 0, "failed": [], "duration": 3.0, **kw}

    def running(self, **kw):
        now = time.time()
        return live.tracking({"run_id": "r1", "author": "claude", "session_id": "s", "tag": "turn", "round": 1,
                              "max_rounds": 2, "reviewers": ["copilot"], "started": now, "expires": now + 300, **kw})

    def test_running(self):
        with self.running(mode="advise", background=True):
            self.assertEqual(live.segment("claude", "s"), "tagteam ⟳")
            self.assertIn("  ⟳ Reviewing in background  claude  copilot … 0s", live.render_watch())
            out = live.render_swiftbar().splitlines()
            i = next(i for i, ln in enumerate(out) if ":circle.fill: claude → :circle.fill: copilot | " in ln)
            self.assertIn('badge="0s"', out[i])
            self.assertTrue(out[i + 1].startswith("--⟳ Reviewing in background | "), out[i + 1])
            self.assertTrue(out[i + 2].startswith("--copilot … 0s | "), out[i + 2])
        with self.running():
            self.assertEqual(live.segment("claude", "s"), "tagteam ⟳")
            self.assertIn("\n--⟳ Reviewing changes, round 1/2 | ", live.render_swiftbar())

    def test_findings(self):
        self.assertEqual(live.summary(self.run_rec()), "● Suggestions: 2 issues, not blocking")
        self.assertEqual(live.summary(self.run_rec(suggestions=1, advisory=1, prior=3)),
                         "● Suggestions: 1 issue, not blocking, 1 minor note")
        self.assertEqual(live.summary(self.run_rec(mode="block", action="block", blocking=1)),
                         "✗ Changes requested: 1 issue to fix (round 1/2)")
        self.assertEqual((live.KINDS["suggestions"]["hex"], live.KINDS["blocked"]["hex"]), ("#3B7DC4,#B3D4FF", "#C8554F,#FFB3B3"))
        live.record_run(self.run_rec())
        state.write_json(state.path("sessions", "claude-s.json"), {"prior": [{"gate": "advise"}, {"gate": "advise"}]})
        self.assertIn("tagteam\x1b[0m \x1b[38;5;153m● 2\x1b[0m", live.segment("claude", "s", color=True))
        self.assertIn("● Suggestions: 2 issues, not blocking  (not blocking, 3s)", live.render_watch())
        row = next(ln for ln in live.render_swiftbar().splitlines() if "→" in ln)
        self.assertIn("copilot  2 suggestions | ", row)
        self.assertIn('tooltip="● Suggestions: 2 issues, not blocking · not blocking"', row)
        self.assertIn("sfcolor1=#3B7DC4,#B3D4FF", row)
        self.assertTrue(live.render_swiftbar().startswith(":person.2.fill: ● 2 | "))

    def test_each_agent_has_its_color(self):
        live.record_run({**self.run_rec(), "reviewers": ["codex", "copilot"]})
        plain, colored = live.render_watch(), live.render_watch(color=True)
        self.assertEqual(re.sub(r"\x1b\[[0-9;]*m", "", colored), plain)     # colors don't shift the columns
        recent = next(ln for ln in colored.splitlines() if " -> " in ln)
        for name in ("claude", "codex", "copilot"):
            self.assertIn(f"\x1b[38;5;{live.AGENTS[name]['ansi']}m{name}", recent)
        row = next(ln for ln in live.render_swiftbar().splitlines() if "→" in ln)
        self.assertIn(":circle.fill: claude → :circle.fill: codex, :circle.fill: copilot  ", row)
        dots = enumerate(["claude", "codex", "copilot"], 2)          # 1 is the outcome icon
        self.assertIn(" ".join(f"sfcolor{i}={live.AGENTS[n]['hex']}" for i, n in dots), row)

    def test_menu_bar_groups_open_issues(self):
        state.write_json(state.path("sessions", "claude-s.json"), {"prior": [
            {**finding("minor", file="b.py", claim="name is unclear"), "gate": "advise"},
            {**finding("blocker", file="a.py", claim="drops the last row"), "gate": "block"}]})
        out = live.render_swiftbar().splitlines()
        text, gray = f"size=12 color={live.TEXT}", "size=11 color=gray"
        i = next(i for i, ln in enumerate(out) if ": 1 to fix | " in ln)
        self.assertIn(live.CODE["blocked"]["hex"], out[i])
        self.assertEqual(out[i + 1:i + 9], [
            'drops the last row | badge="a.py:10" color=' + live.TEXT, f"--a.py:10 | {text}", f"--blocker · claude s | {gray}",
            f"--drops the last row | {text}", f"--Evidence | {gray}", f"--e | {text}", f"--Fix | {gray}", f"--f | {text}"])
        self.assertIn(": 1 suggestion | ", out[i + 10])
        self.assertIn(live.CODE["suggestions"]["hex"], out[i + 10])
        self.assertEqual(out[i + 11], 'name is unclear | badge="b.py:10" color=' + live.TEXT)

    def test_menu_bar_rows_stay_short_and_keep_the_full_text(self):
        claim = 'a "quoted" claim | with\na newline ' + "and more words " * 20
        state.write_json(state.path("sessions", "claude-s.json"), {"prior": [
            {**finding(file="deep/folder/" + "long_name" * 5 + ".py", claim=claim), "gate": "block"}]})
        live.record_run(self.run_rec(reviewers=[], reason='broken "config" ' + "very long reason " * 20))
        out = live.render_swiftbar().splitlines()
        body = out[2:]
        for ln in body:
            self.assertLessEqual(len(ln.split(" | ")[0]), 80, ln)
        row = next(i for i, ln in enumerate(out) if ln.startswith("a 'quoted'") or ln.startswith('a "quoted"'))
        self.assertRegex(out[row], r'^a "quoted" claim ¦ with a newline .*… \| badge="….*py:10" color=')
        shown = " ".join(ln[2:].split(" | ")[0] for ln in out[row + 3:] if ln.startswith("--"))
        self.assertIn(" ".join(claim.replace("|", "¦").split()), shown)
        problem = next(ln for ln in body if ln.startswith("■"))
        self.assertIn("very long reason " * 20 + "(claude s)", problem)                 # whole in the tooltip
        self.assertIn("tooltip=\"■ not reviewed: broken 'config' ", problem)

    def test_menu_bar_submenu_rows_stay_enabled(self):
        state.write_json(state.path("sessions", "claude-s.json"), {"prior": [
            {**finding(file="a.py", line=i), "gate": "advise"} for i in range(7)]})
        live.record_run(self.run_rec(run_id="r9"))
        state.write_json(state.path("runs", "r9", "verdict.json"), {"advisory": [finding("nit")]})
        with self.running():
            out = live.render_swiftbar().splitlines()
        depth = lambda ln: (len(ln) - len(ln.lstrip("-"))) // 2  # noqa: E731
        parents = [a for a, b in zip(out, out[1:]) if a.strip("-") and b.strip("-") and depth(b) > depth(a)]
        self.assertEqual(len(parents), 13)      # 7 findings, "2 more…", a running review, the notes and one note, recent, counts
        for ln in parents:                      # SwiftBar's in-place update disables a row with no color and no click
            self.assertIn(f"color={live.TEXT}", ln)

    def test_menu_bar_text_cannot_pass_for_a_submenu_marker(self):
        state.write_json(state.path("sessions", "claude-s.json"), {"prior": [
            {**finding(claim="--force is ignored"), "evidence": "---", "suggested_fix": "-- keep it", "gate": "block"}]})
        out = live.render_swiftbar().splitlines()
        i = next(i for i, ln in enumerate(out) if ": 1 to fix | " in ln)
        self.assertRegex(out[i + 1], "^[^-]--force is ignored")         # SwiftBar nests a row per leading "--"
        for text in ("--force is ignored", "---", "-- keep it"):
            self.assertTrue(any(re.match(f"--[^-]{text} \\| size=12", ln) for ln in out), text)

    def test_menu_bar_lists_every_issue_and_minor_note(self):
        state.write_json(state.path("sessions", "claude-s.json"), {"prior": [
            {**finding(file="a.py", line=i, claim=f"issue {i}"), "gate": "advise"} for i in range(10)]})
        live.record_run(self.run_rec(run_id="r9"))
        note = {**finding("nit", file="c.py", claim="a typo in the docstring"), "reviewers": ["agy"]}
        state.write_json(state.path("runs", "r9", "verdict.json"), {"action": "allow", "advisory": [note]})
        out = live.render_swiftbar().splitlines()
        rows = [l for l in out if l.startswith("issue ")]
        more = [l for l in out if l.startswith("--issue ") and "badge=" in l]
        self.assertEqual((len(rows), len(more)), (5, 5))                # past 5, a submenu
        self.assertIn(f"5 more… | color={live.TEXT}", out)
        self.assertIn(f"----f | size=12 color={live.TEXT}", out)
        i = out.index(f"1 minor note | color={live.TEXT}")
        self.assertEqual(out[i + 1], '--a typo in the docstring | badge="c.py:10" color=' + live.TEXT)
        self.assertIn("----nit · agy · claude s | size=11 color=gray", out[i + 2:i + 5])

    def test_status_command(self):
        live.record_run(self.run_rec())
        out = io.StringIO()
        with self.running(mode="advise", background=True), mock.patch.object(quota, "headroom", return_value=None), \
                contextlib.redirect_stdout(out):
            cli.status(7)
        self.assertRegex(out.getvalue(), r"r1  claude  -> copilot  \d+s  in background")
        self.assertIn("● Suggestions: 2 issues, not blocking  (not blocking)", out.getvalue())

    def test_on_review_gets_the_mode(self):
        write_user_config('[hooks]\non_review = "true"\n')
        with mock.patch("subprocess.Popen") as popen:
            live.record_run(self.run_rec())
        self.assertEqual(popen.call_args.kwargs["env"]["TAGTEAM_MODE"], "advise")


if __name__ == "__main__":
    unittest.main()
