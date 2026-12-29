"""health.problems over the run shapes core records, and the standing problems in tagteam's state files."""
import dataclasses
import pathlib
import time
import unittest
from unittest import mock

from tests.helpers import HookRig, state, use_toml, write_user_config  # isort: skip
from tagteam import harnesses, health, limits, live, quota, runner  # noqa: E402


def run(**kw):
    return {"ts": time.time(), "run_id": "r", "author": "claude", "session_id": "s", "tag": "turn", "round": 1,
            "max_rounds": 2, "prior": 0, "reviewers": ["copilot", "agy"], "action": "allow", "blocking": 0,
            "suggestions": 0, "advisory": 0, "failed": [], "duration": 3.0, **kw}


def slot(kind, lens, reviewer, outcome, **kw):
    return {"kind": kind, "lens": lens, "reviewer": reviewer, "outcome": outcome, **kw}


def lines(r):
    return [health.line(p) for p in health.problems(r, maintenance=False)]


class TurnProblems(unittest.TestCase):
    def test_a_fallback_that_finished_the_work_is_no_problem(self):
        r = run(assignments=[slot("code", "correctness", "agy", "error", reason="boom", covered_by="copilot")],
                fallback_for={"copilot": "agy"}, failed=["agy"])
        self.assertEqual(lines(r), [])

    def test_an_uncovered_slot_is_named_with_its_reason(self):
        r = run(assignments=[slot("code", "correctness", "copilot", "ok"),
                             slot("code", "tests", "agy", "timeout", seconds=239.6)])
        self.assertEqual(health.problems(r, maintenance=False),
                         [health.Problem("degraded", "turn", "code/tests", "not reviewed: agy timed out (240s)", None)])
        self.assertEqual(lines(r), ["▲ code/tests not reviewed: agy timed out (240s)"])

    def test_a_kind_with_every_lens_missing_is_named_by_kind(self):
        r = run(assignments=[slot("code", "correctness", "copilot", "ok"), slot("design", "design", "agy", "auth"),
                             slot("design", "correctness", None, "excluded", reason="no eligible reviewer")])
        self.assertEqual(lines(r), ["▲ design not reviewed: agy not logged in · no eligible reviewer"])

    def test_no_covered_slot_is_broken(self):
        r = run(reviewers=["opencode", "agy"], failed=["opencode", "agy"],
                assignments=[slot("code", "correctness", "opencode", "timeout", seconds=240),
                             slot("code", "tests", "agy", "timeout", seconds=238)])
        self.assertEqual(lines(r), ["■ not reviewed: opencode, agy timed out (240s)"])

    def test_run_reasons(self):
        self.assertEqual(lines(run(reviewers=[], reason="no reviewers configured")),
                         ["■ not reviewed: no reviewers configured → tagteam install"])
        self.assertEqual(lines(run(reviewers=[], reason="interrupted")),
                         ["■ not reviewed: stopped before reviewers finished"])
        self.assertEqual(lines(run(reviewers=[], reason="reverted")), [])

    def test_a_reissued_verdict_is_no_problem(self):
        self.assertEqual(lines(run(reviewers=[], action="block", assignments=[], blocking=2)), [])

    def test_legacy_runs(self):
        self.assertEqual(lines(run(failed=["agy"])), ["▲ partly reviewed: agy failed"])
        self.assertEqual(lines(run(reviewers=["agy", "copilot"], failed=["agy"], fallback_for={"copilot": "agy"})), [])
        self.assertEqual(lines(run(failed=["copilot", "agy"])), ["■ not reviewed: copilot, agy failed"])
        self.assertEqual(lines(run(reviewers=[])), ["■ not reviewed: no reviewer was available"])
        self.assertEqual(lines(run()), [])

    def test_a_turn_problem_goes_with_its_run_after_a_day(self):
        r = run(reviewers=[], reason="interrupted", ts=time.time() - 86401)
        self.assertEqual(lines(r), [])

    def test_a_disabled_reviewer_and_a_changed_repo_are_turn_problems(self):
        r = run(assignments=[slot("code", "correctness", "copilot", "ok")], disabled=["copilot"],
                real_repo_changed=["a.py"])
        self.assertEqual(lines(r), ["▲ copilot disabled: wrote outside read-only → tagteam doctor --clear",
                                    "▲ your repo changed during review → see tagteam.log"])


class Maintenance(unittest.TestCase):
    def setUp(self):
        write_user_config(use_toml(["copilot", "agy", "codex"]))

    def maint(self):
        return [health.line(p) for p in health.problems()]

    def test_healthy_state_has_no_problems(self):
        self.assertEqual(self.maint(), [])

    def test_each_source(self):
        health.save({"reviewers": {"agy": {"status": "needs_you", "reason": "not logged in → log in to agy"},
                                   "copilot": {"status": "demoted", "reason": "most recent calls failed"}},
                     "authors": {"codex": {"status": "needs_you", "reason": "stale hooks → tagteam install"}}})
        limits.disable("agy", "wrote x")                     # agy already needs you: listed once
        quota.cooldown("codex", 15)
        live.note_error()
        self.assertEqual(self.maint(), ["▲ agy: not logged in → log in to agy",
                                        "▲ copilot: demoted: most recent calls failed",
                                        "▲ codex: stale hooks → tagteam install",
                                        "▲ hooks: 1 hook error in 24h → see tagteam.log"])
        health.save({})
        self.assertEqual(self.maint(), ["▲ agy: disabled: wrote outside read-only → tagteam doctor --clear",
                                        "▲ codex: paused 15 more min after failures → tagteam doctor --clear",
                                        "▲ hooks: 1 hook error in 24h → see tagteam.log"])

    def test_unapproved_codex_hooks(self):
        h = harnesses.ALL["codex"]
        hooks = h.hooks_path()
        hooks.parent.mkdir(parents=True, exist_ok=True)
        hooks.write_text('{"hooks": {"Stop": [{"hooks": [{"command": ": tagteam-hook-form=1; tagteam hook codex turn-end"}]}]}}')
        for trust, want in (("unapproved", ["▲ codex: hooks not approved, so its turns aren't reviewed → approve them "
                                            "in codex (/hooks)"]), ("trusted", [])):
            with mock.patch.dict(harnesses.ALL, {"codex": dataclasses.replace(h, hook_trust=lambda t=trust: t)}):
                self.assertEqual(self.maint(), want)

    def test_unreadable_safety_state_and_config_error(self):
        state.path("disabled.json").write_text("{nope")
        self.assertEqual(self.maint(), ["▲ reviewers: safety state unreadable, so none review → tagteam doctor --clear"])
        state.HOME.joinpath("config.toml").write_text("[[[")
        self.assertIn("▲ config: config error → tagteam config", self.maint())


class Recorded(HookRig, unittest.TestCase):
    def tearDown(self):
        self.unrig()

    def test_a_routing_gap_is_recorded_and_named(self):
        self.rig(use_toml(["copilot", "agy"]))
        quota.cooldown("agy", 15)
        self.assertEqual(lines(self.large_change()), ["▲ code/tests not reviewed: no eligible reviewer (agy paused)"])

    def test_a_lone_reviewer_covers_a_large_change(self):
        self.rig(use_toml(["claude", "codex"]))
        last = self.large_change()
        self.assertEqual([(a["lens"], a["reviewer"], a["outcome"]) for a in last["assignments"]],
                         [("correctness", "codex", "ok"), ("tests", "codex", "ok")])
        self.assertEqual((last["reviewers"], lines(last)), (["codex"], []))
        self.assertEqual(len(self.calls), 1)                                      # one run, both checks
        prompt = self.calls[0]["codex"]
        self.assertIn("Your lens: CORRECTNESS", prompt)
        self.assertIn("Your lens: TESTS & EDGE CASES", prompt)
        self.assertEqual(prompt.count("### feature.py"), 1)                       # its diff is sent once

    def large_change(self):
        self.run_hook("claude", "x", self.claude("UserPromptSubmit", prompt="add feature"))
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 200)       # large: two slots
        with mock.patch.object(runner, "run_all", self.fake_run_all({})):
            self.run_hook("claude", "x", self.claude("Stop", stop_hook_active=False))
        return state.read_jsonl(state.path("runs.jsonl"))[-1]

    def test_a_fallback_that_covered_a_failed_reviewer_leaves_no_problem(self):
        self.rig(use_toml(["agy", "copilot"]))

        def run_all(jobs, cfg, cwd, run_dir, deadline, on_done=None):
            out = {"agy": ({"reviewer": "agy", "ok": False, "duration": 2, "error": "boom"}, None)}
            more = on_done("agy", out["agy"][0]) or {}
            for n in more:
                out[n] = ({"reviewer": n, "ok": True, "duration": 5}, {"verdict": "approve", "summary": "", "findings": []})
                on_done(n, out[n][0])
            return out
        self.run_hook("claude", "x", self.claude("UserPromptSubmit", prompt="add feature"))
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 20)
        with mock.patch.object(runner, "run_all", run_all):
            self.run_hook("claude", "x", self.claude("Stop", stop_hook_active=False))
        last = state.read_jsonl(state.path("runs.jsonl"))[-1]
        self.assertEqual((last["fallback_for"], last["failed"]), ({"copilot": "agy"}, ["agy"]))
        self.assertEqual(lines(last), [])

    def test_an_unavailable_reviewer_says_why(self):
        self.rig(use_toml(["copilot", "agy"]))
        quota.cooldown("copilot", 15)
        limits.disable("agy", "wrote x")
        self.run_hook("claude", "x", self.claude("UserPromptSubmit", prompt="add feature"))
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 20)
        with mock.patch.object(runner, "run_all", self.fake_run_all({})):
            self.run_hook("claude", "x", self.claude("Stop", stop_hook_active=False))
        last = state.read_jsonl(state.path("runs.jsonl"))[-1]
        self.assertEqual(lines(last), ["■ not reviewed: no eligible reviewer (copilot paused, agy disabled)"])


if __name__ == "__main__":
    unittest.main()
