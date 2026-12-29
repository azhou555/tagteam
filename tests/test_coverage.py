"""A partial review closes only what it re-checked, caches nothing, and keeps the review point for a retry."""
import os
import pathlib
import unittest
from unittest import mock

from tests.helpers import FULL, HookRig, finding, make_repo, sh, state, use_toml

from tagteam import cli, core, quota, runner, verdict

DOC = "docs/notes.md"
QUOTA = ('routing.mode = "quota"\nreview.per_change.docs = 1\n'       # agy takes design, copilot code,
         'review.blocking.docs = false\n')                          # in the background


def approve():
    return {"verdict": "approve", "summary": "", "findings": []}


class Coverage(HookRig, unittest.TestCase):
    def setUp(self):
        self.n = 0

    def tearDown(self):
        self.unrig()

    def start(self):
        self.run_hook("claude", "x", self.claude("UserPromptSubmit", prompt="add feature"))

    def edit(self, code=True, doc=True):
        self.n += 1
        if code:
            pathlib.Path(self.repo, "feature.py").write_text(f"a = {self.n}\n" * 20)
        if doc:
            pathlib.Path(self.repo, "docs").mkdir(exist_ok=True)
            pathlib.Path(self.repo, DOC).write_text(f"# Notes {self.n}\n" + "line\n" * 10)

    def stop(self, results=None, timeout=(), lens=None):
        def run_all(jobs, cfg, cwd, run_dir, deadline, on_done=None):
            self.calls.append(jobs)
            if lens:                                         # time out whoever holds this lens
                timeout = [r for r, p in jobs.items() if lens in p]
            else:
                timeout = timeouts
            out = {r: ({"reviewer": r, "ok": r not in timeout, "timed_out": r in timeout, "duration": 240},
                       None if r in timeout else (results or {}).get(r, approve())) for r in jobs}
            for r, (meta, _) in out.items():
                on_done(r, meta)
            return out
        timeouts = timeout
        with mock.patch.object(runner, "run_all", run_all):
            return self.run_hook("claude", "x", self.claude("Stop", stop_hook_active=True, last_assistant_message="done"))

    def session(self):
        return state.read_json(state.path("sessions", "claude-sess1.json"))

    def last_run(self):
        return state.read_jsonl(state.path("runs.jsonl"))[-1]

    def design_note(self):
        return {"verdict": "changes_requested", "summary": "",
                "findings": [finding(file=DOC, line=1, claim="the notes contradict the spec")]}

    def test_a_timed_out_kind_keeps_its_suggestion_open(self):
        self.rig(QUOTA + use_toml(["copilot", "agy"]), small_blocks=False)
        self.start()
        self.edit()
        self.stop({"agy": self.design_note()})
        self.assertEqual([f["claim"] for f in self.session()["prior"]], ["the notes contradict the spec"])
        self.edit()
        self.stop(timeout=("agy",))                          # code re-checked, design not
        self.assertIn("agy", self.calls[-1])
        self.assertEqual([f["claim"] for f in self.session()["prior"]], ["the notes contradict the spec"])

    def test_a_partial_allow_reviews_the_missing_slot_at_an_unchanged_stop(self):
        self.rig(QUOTA + use_toml(["copilot", "agy"]), small_blocks=False)
        self.start()
        self.edit()
        self.stop(timeout=("agy",))
        self.start()                                         # the next prompt keeps the owed review point
        self.stop()                                          # nothing changed since
        self.assertEqual(len(self.calls), 2)
        self.assertIn("design", self.calls[-1]["agy"])

    def test_a_paused_second_reviewer_leaves_tests_uncovered_and_uncached(self):
        self.rig(use_toml(["copilot", "agy"]))
        quota.cooldown("agy", 15)
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 200)       # large: two slots
        self.stop()
        slots = {(a["kind"], a["lens"]): a for a in self.last_run().get("assignments", [])}
        self.assertIn(("code", "tests"), slots)
        self.assertEqual(slots[("code", "correctness")]["outcome"], "ok")
        self.assertEqual((slots[("code", "tests")]["reviewer"], slots[("code", "tests")]["outcome"]),
                         (None, "excluded"))
        self.assertFalse(self.session().get("digests"))
        self.stop()                                          # a gap no retry can fill holds nothing
        self.assertEqual(len(self.calls), 1)

    def test_a_code_only_verdict_leaves_open_a_design_finding_from_a_mixed_assignment(self):
        self.rig(QUOTA + use_toml(["copilot", "agy"]), small_blocks=False)
        self.start()
        self.edit()
        with mock.patch.object(core, "headroom_map", return_value={**FULL, "agy": 0.0}):   # agy out of quota:
            self.stop({"copilot": self.design_note()})       # copilot holds code/correctness and design/design
        self.assertEqual(self.calls[-1].keys(), {"copilot"})
        self.edit()
        self.stop(timeout=("agy",))                          # copilot re-checks code only
        self.assertEqual(self.calls[-1].keys(), {"copilot", "agy"})
        self.assertEqual([f["claim"] for f in self.session()["prior"]], ["the notes contradict the spec"])

    def test_a_blocker_nobody_rechecked_still_blocks(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        pathlib.Path(self.repo, "a.py").write_text("a = 1\n" * 200)                 # large: correctness and tests
        blocker = {"verdict": "changes_requested", "summary": "",
                   "findings": [finding("blocker", file="a.py", line=3, claim="a() drops the last row")]}
        self.assertEqual(self.stop({"copilot": blocker})["decision"], "block")
        pathlib.Path(self.repo, "a.py").write_text("a = 2\n" * 200)                 # a fix round
        out = self.stop(timeout=("copilot",))                # its raiser timed out; agy approves
        self.assertEqual(out.get("decision"), "block")
        self.assertTrue(out["reason"].startswith("[tagteam] ✗ 1 to fix (agy · round 2/2)."), out["reason"])
        self.assertIn("a() drops the last row", out["reason"])
        self.assertEqual([(f["claim"], f["gate"]) for f in self.session()["prior"]], [("a() drops the last row", "block")])

    def test_an_unrelated_edit_leaves_a_blocker_open(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        pathlib.Path(self.repo, "a.py").write_text("a = 1\n" * 200)                 # large: correctness and tests
        blocker = {"verdict": "changes_requested", "summary": "",
                   "findings": [finding("blocker", file="a.py", line=3, claim="a() drops the last row")]}
        self.assertEqual(self.stop({"copilot": blocker})["decision"], "block")
        pathlib.Path(self.repo, "b.py").write_text("b = 1\n" * 200)                 # only b.py changes
        out = self.stop()                                    # every slot covered, on b.py only
        self.assertEqual(out.get("decision"), "block")       # nobody re-checked a.py: it still blocks
        self.assertIn("a() drops the last row", out["reason"])
        self.assertEqual([f["claim"] for f in self.session()["prior"]], ["a() drops the last row"])
        pathlib.Path(self.repo, "a.py").write_text("a = 2\n" * 200)                 # the fix, in its own file
        self.stop()                                          # the confirm round re-checks a.py: it closes
        self.assertEqual(self.session()["prior"], [])

    def test_a_fileless_finding_closes_on_a_fully_covered_verdict(self):
        self.rig(use_toml(["copilot"]))
        self.start()
        pathlib.Path(self.repo, "a.py").write_text("a = 1\n" * 20)
        general = {"verdict": "changes_requested", "summary": "",
                   "findings": [finding("blocker", file="", line=None, claim="no tests were added")]}
        self.assertEqual(self.stop({"copilot": general})["decision"], "block")
        pathlib.Path(self.repo, "b.py").write_text("b = 1\n" * 20)
        self.assertNotIn("decision", self.stop())
        self.assertEqual(self.session()["prior"], [])

    def test_a_smaller_diff_on_the_same_paths_still_reruns_the_owed_tests_slot(self):
        self.rig(use_toml(["copilot", "agy"]))
        base = [f"a{i} = {i}\n" for i in range(100)]
        pathlib.Path(self.repo, "feature.py").write_text("".join(base))
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-qm", "feature")
        self.start()
        changed = [f"a{i} = -{i}\n" for i in range(80)] + base[80:]
        pathlib.Path(self.repo, "feature.py").write_text("".join(changed))      # 160 lines: large
        self.assertEqual(self.stop(timeout=("agy",)),
                         {"systemMessage": "[tagteam] ▲ code/tests not reviewed: agy timed out (240s)"})
        pathlib.Path(self.repo, "feature.py").write_text("".join(base[:40] + changed[40:]))   # 80 lines: small
        self.stop()
        self.assertEqual(sorted(self.calls[-1]), ["agy", "copilot"])     # code/tests is still owed

    def test_a_retry_with_one_reviewer_left_gives_it_the_owed_slot(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 200)      # large: correctness and tests
        self.stop(timeout=("agy",))                          # copilot passed correctness, agy's tests timed out
        with mock.patch.object(quota, "cooling", lambda r: r == "agy"):
            self.stop()
        self.assertEqual(list(self.calls[-1]), ["copilot"])
        self.assertIn("TESTS & EDGE CASES", self.calls[-1]["copilot"])
        self.assertNotIn("Your lens: CORRECTNESS", self.calls[-1]["copilot"])

    def test_a_repeat_marked_advisory_does_not_demote_an_unrechecked_blocker(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        pathlib.Path(self.repo, "a.py").write_text("a = 1\n" * 200)
        general = {"verdict": "changes_requested", "summary": "",
                   "findings": [finding("blocker", file="", line=None, claim="no tests were added")]}
        self.assertEqual(self.stop({"copilot": general})["decision"], "block")
        decide = verdict.decide

        def demoted(*a, **k):                                # e.g. mixed ownership: a fileless repeat advises
            action, issues, advisory = decide(*a, **k)
            return "allow", [{**i, "gate": "advise"} for i in issues], advisory
        with mock.patch.object(verdict, "decide", demoted):
            out = self.stop({"copilot": general}, timeout=("agy",))
        self.assertEqual(out.get("decision"), "block")

    def test_a_second_lens_repeating_a_blocker_cannot_close_it_alone(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        pathlib.Path(self.repo, "a.py").write_text("a = 1\n" * 200)                 # copilot correctness, agy tests
        bug = {"verdict": "changes_requested", "summary": "",
               "findings": [finding("blocker", file="a.py", line=3, claim="a() drops the last row")]}
        self.assertEqual(self.stop({"copilot": bug})["decision"], "block")
        pathlib.Path(self.repo, "a.py").write_text("a = 2\n" * 200)
        self.stop({"agy": bug}, timeout=("copilot",))         # tests repeats it while correctness is out
        self.start()
        pathlib.Path(self.repo, "a.py").write_text("a = 3\n" * 200)
        self.stop(timeout=("copilot",))                      # tests approves; correctness still out
        self.assertEqual([f["claim"] for f in self.session()["prior"]], ["a() drops the last row"])

    def test_a_short_pool_retry_keeps_owing_the_slot_it_could_not_reach(self):
        self.rig('review.per_change.large = 3\n' + use_toml(["copilot", "agy", "codex"]))
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 200)
        self.stop(timeout=("agy", "codex"))                  # correctness passed; tests and design timed out
        with mock.patch.object(quota, "cooling", lambda r: r != "copilot"):
            self.stop()                                      # one reviewer: it takes tests
        self.assertIn("TESTS & EDGE CASES", self.calls[-1]["copilot"])
        self.start()                                         # the round cap ended that turn; the owed slot carries
        self.stop()                                          # nothing changed: design is still owed
        self.assertEqual(len(self.calls), 3)
        self.assertTrue(any("Your lens: DESIGN" in p for p in self.calls[-1].values()))

    def suggestion(self, claim="the loop skips the last item", file="feature.py"):
        return {"verdict": "changes_requested", "summary": "", "findings": [finding(file=file, line=3, claim=claim)]}

    def dismiss(self, where, reason="git itself fails in that layout"):
        with mock.patch("os.getcwd", return_value=self.repo):
            return cli.main(["dismiss", where, "--reason", reason])

    def test_a_dismissed_suggestion_leaves_the_list_and_reviewers_see_why(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        self.assertEqual(len(self.session()["prior"]), 1)
        self.dismiss("feature.py:3")
        self.assertEqual(self.session()["prior"], [])
        self.start()
        self.assertEqual(self.session()["dismissed"][0]["reason"], "git itself fails in that layout")
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})            # raised again as a suggestion: stays dismissed
        self.assertIn("git itself fails in that layout", self.calls[-1]["copilot"])
        self.assertEqual(self.session()["prior"], [])

    def test_a_blocker_cannot_be_dismissed(self):
        self.rig(use_toml(["copilot"]))
        self.start()
        self.edit(doc=False)
        bug = {"verdict": "changes_requested", "summary": "", "findings": [finding("blocker", file="feature.py", line=3)]}
        self.assertEqual(self.stop({"copilot": bug})["decision"], "block")
        with self.assertRaises(SystemExit) as e:
            self.dismiss("feature.py:3")
        self.assertIn("blocking", str(e.exception.code))
        self.assertEqual(len(self.session()["prior"]), 1)

    def test_a_suggestion_on_an_ignored_file_closes_at_the_next_review(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        pathlib.Path(self.repo, ".gitignore").write_text("scratch/\n")
        pathlib.Path(self.repo, "scratch").mkdir()
        pathlib.Path(self.repo, "scratch", "x.py").write_text("x = 1\n")
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion(file="scratch/x.py")})
        self.assertEqual(len(self.session()["prior"]), 1)
        self.edit(doc=False)
        self.stop()
        self.assertEqual(self.session()["prior"], [])

    def test_a_dismissed_major_stays_closed_when_the_next_review_blocks(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)                                 # small: advisory
        self.stop({"copilot": self.suggestion()})
        self.dismiss("feature.py:3")
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("b = 1\n" * 200)     # large: blocking
        self.assertNotIn("decision", self.stop({"copilot": self.suggestion()}))
        self.assertEqual(self.session()["prior"], [])

    def test_a_dismissed_suggestion_raised_as_a_blocker_comes_back(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        self.dismiss("feature.py:3")
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("b = 1\n" * 200)
        worse = {"verdict": "changes_requested", "summary": "",
                 "findings": [finding("blocker", file="feature.py", line=3, claim="the loop skips the last item")]}
        self.assertEqual(self.stop({"copilot": worse})["decision"], "block")

    def test_dismiss_needs_a_session_when_two_have_it_open(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        other = state.path("sessions", "claude-sess2.json")
        state.write_json(other, {**self.session(), "prior": [{**self.session()["prior"][0], "claim": "another claim"}]})
        with self.assertRaises(SystemExit) as e:
            self.dismiss("feature.py:3")
        self.assertIn("--session", str(e.exception.code))
        with mock.patch("os.getcwd", return_value=self.repo):
            cli.main(["dismiss", "feature.py:3", "--session", "claude-sess2", "--reason", "r"])
        self.assertEqual((len(self.session()["prior"]), state.read_json(other)["prior"]), (1, []))

    def test_a_retry_that_times_out_again_stops_owing_the_slot(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 200)
        self.stop(lens="TESTS & EDGE CASES")                 # tests owed
        self.stop(lens="TESTS & EDGE CASES")                 # the retry fails too: drop it, don't hold
        self.start()
        self.stop()                                          # nothing changed and nothing owed: no review
        self.assertEqual(len(self.calls), 2)

    def test_a_dismissal_during_a_background_review_holds(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        self.run_detached = False
        self.edit(doc=False)
        self.stop()                                          # the job snapshots the open suggestion
        self.dismiss("feature.py:3")
        def run_all(jobs, cfg, cwd, run_dir, deadline, on_done=None):
            for r in jobs:
                on_done(r, {"reviewer": r, "ok": True, "timed_out": False, "duration": 1})
            return {r: ({"reviewer": r, "ok": True, "timed_out": False, "duration": 1}, self.suggestion()) for r in jobs}
        with mock.patch.object(runner, "run_all", run_all):
            core.background(self.detached[-1])
        self.assertEqual(self.session()["prior"], [])

    def test_a_suggestion_in_a_nested_worktree_stays_open(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        pathlib.Path(self.repo, ".gitignore").write_text("wt/\n")
        nested = pathlib.Path(self.repo, "wt")
        nested.mkdir()
        sh(str(nested), "git", "init", "-q")
        nested.joinpath("x.py").write_text("x = 1\n")
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion(file="wt/x.py")})
        self.edit(doc=False)
        self.stop()                                          # unrelated review: wt/x.py is still reviewable
        self.assertEqual([f["file"] for f in self.session()["prior"]], ["wt/x.py"])

    def test_a_dismissed_major_quoted_with_the_sandbox_path_stays_closed(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        self.dismiss("feature.py:3")
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("b = 1\n" * 200)     # large: blocking, sandboxed

        def run_all(jobs, cfg, cwd, run_dir, deadline, on_done=None):
            self.calls.append(jobs)
            self.cwds = cwd
            meta = {"ok": True, "timed_out": False, "duration": 1}
            for r in jobs:
                on_done(r, {"reviewer": r, **meta})
            return {r: ({"reviewer": r, **meta}, self.suggestion(file=str(pathlib.Path(cwd[r], "feature.py"))))
                    for r in jobs}
        with mock.patch.object(runner, "run_all", run_all):
            out = self.run_hook("claude", "x", self.claude("Stop", stop_hook_active=True, last_assistant_message="d"))
        self.assertNotEqual(os.path.realpath(self.cwds["copilot"]), os.path.realpath(self.repo))   # really sandboxed
        self.assertNotIn("decision", out)
        self.assertEqual(self.session()["prior"], [])

    def test_a_finding_on_a_tracked_dangling_symlink_stays_open(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        os.symlink("missing-target", os.path.join(self.repo, "link.py"))
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-qm", "link")
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion(file="link.py")})
        self.edit(doc=False)
        self.stop()
        self.assertEqual([f["file"] for f in self.session()["prior"]], ["link.py"])

    def test_a_dismissed_major_spelled_with_dot_slash_stays_closed(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        self.dismiss("feature.py:3")
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("b = 1\n" * 200)     # large: blocking
        self.assertNotIn("decision", self.stop({"copilot": self.suggestion(file="./feature.py")}))
        self.assertEqual(self.session()["prior"], [])

    def test_dismissals_stay_with_their_repo(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        self.dismiss("feature.py:3")
        other = make_repo()
        self.run_hook("claude", "x", {**self.claude("UserPromptSubmit", prompt="elsewhere"), "cwd": other})
        self.assertEqual(self.session()["dismissed"], [])

    def by_lens(self, results):
        """run_all whose reviewers answer by the lens in their prompt: {lens text: result or None (timeout)}."""
        def run_all(jobs, cfg, cwd, run_dir, deadline, on_done=None):
            self.calls.append(jobs)
            out = {}
            for r, prompt in jobs.items():
                res = next((v for k, v in results.items() if k in prompt), approve())
                meta = {"reviewer": r, "ok": res is not None, "timed_out": res is None, "duration": 1}
                on_done(r, meta)
                out[r] = (meta, res)
            return out
        return run_all

    def test_a_plan_blocker_holds_when_its_lens_times_out_and_another_approves(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        issue = {"verdict": "changes_requested", "summary": "",
                 "findings": [finding("blocker", file="(proposed plan)", line=None, claim="step three has no rollback")]}
        gate = lambda plan: self.run_hook("claude", "x", self.claude("PreToolUse", tool_name="ExitPlanMode",  # noqa: E731
                                                                     tool_input={"plan": plan}))
        with mock.patch.object(runner, "run_all", self.by_lens({"Your lens: DESIGN": issue})):
            self.assertEqual(gate("1. a\n2. b\n")["hookSpecificOutput"]["permissionDecision"], "deny")
        with mock.patch.object(runner, "run_all", self.by_lens({"Your lens: DESIGN": None})):
            out = gate("1. a\n2. b\n3. roll back b if it fails\n")        # revised; design times out
        self.assertEqual(len(self.calls), 2)
        self.assertEqual((out or {}).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")

    def test_a_small_fix_reroutes_the_lens_its_open_blocker_needs(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 200)      # large: correctness and tests
        bug = {"verdict": "changes_requested", "summary": "",
               "findings": [finding("blocker", file="feature.py", line=3, claim="no test covers the empty list")]}
        hook = lambda: self.run_hook("claude", "x", self.claude("Stop", stop_hook_active=True,  # noqa: E731
                                                                last_assistant_message="done"))
        with mock.patch.object(runner, "run_all", self.by_lens({"TESTS & EDGE CASES": bug})):
            self.assertEqual(hook()["decision"], "block")
        pathlib.Path(self.repo, "feature.py").write_text("a = 1\n" * 199 + "b = 2\n")   # one-line fix: small
        with mock.patch.object(runner, "run_all", self.by_lens({})):
            out = hook()
        self.assertTrue(any("TESTS & EDGE CASES" in p for p in self.calls[-1].values()))
        self.assertNotIn("decision", out)
        self.assertEqual(self.session()["prior"], [])

    def test_a_suggestion_stored_with_dot_slash_stays_dismissed(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        sf = state.path("sessions", "claude-sess1.json")
        old = self.session()
        state.write_json(sf, {**old, "prior": [{**old["prior"][0], "file": "./feature.py"}]})   # saved pre-upgrade
        self.dismiss("./feature.py:3")
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("b = 1\n" * 200)     # large: blocking
        self.assertNotIn("decision", self.stop({"copilot": self.suggestion()}))

    def test_a_revised_plan_nobody_could_review_fails_open_and_keeps_its_blocker(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        issue = {"verdict": "changes_requested", "summary": "",
                 "findings": [finding("blocker", file="(proposed plan)", line=None, claim="step three has no rollback")]}
        gate = lambda plan: self.run_hook("claude", "x", self.claude("PreToolUse", tool_name="ExitPlanMode",  # noqa: E731
                                                                     tool_input={"plan": plan}))
        with mock.patch.object(runner, "run_all", self.by_lens({"Your lens: DESIGN": issue})):
            gate("1. a\n2. b\n")
        with mock.patch.object(runner, "run_all", self.by_lens({"Your lens": None})):     # everyone times out
            out = gate("1. a\n2. b\n3. roll back b if it fails\n")
        self.assertEqual(len(self.calls), 2)
        self.assertNotEqual((out or {}).get("hookSpecificOutput", {}).get("permissionDecision"), "deny")   # fails open
        self.assertEqual([f["claim"] for f in self.session()["plan_prior"]], ["step three has no rollback"])
        with mock.patch.object(runner, "run_all", self.by_lens({"Your lens: DESIGN": issue})):    # next try: still held
            out = gate("1. a\n2. b\n3. roll back b\n")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_fileless_suggestion_closes_on_a_fully_covered_approval(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": {"verdict": "changes_requested", "summary": "",
                               "findings": [finding(file="", line=None, claim="no tests were added")]}})
        self.assertEqual([f["claim"] for f in self.session()["prior"]], ["no tests were added"])
        self.edit(doc=False)
        self.stop()
        self.assertEqual(self.session()["prior"], [])

    def test_a_suggestion_saved_with_an_absolute_path_stays_dismissed(self):
        self.rig(use_toml(["copilot"]), small_blocks=False)
        self.start()
        self.edit(doc=False)
        self.stop({"copilot": self.suggestion()})
        sf, old = state.path("sessions", "claude-sess1.json"), self.session()
        legacy = os.path.join(self.repo, "feature.py")
        state.write_json(sf, {**old, "prior": [{**old["prior"][0], "file": legacy}]})   # saved by an older version
        self.dismiss(f"{legacy}:3")
        self.start()
        pathlib.Path(self.repo, "feature.py").write_text("b = 1\n" * 200)     # large: blocking
        self.assertNotIn("decision", self.stop({"copilot": self.suggestion()}))

    def test_a_fix_round_nobody_could_review_fails_open_and_keeps_the_blocker(self):
        self.rig(use_toml(["copilot", "agy"]))
        self.start()
        pathlib.Path(self.repo, "a.py").write_text("a = 1\n" * 200)
        bug = {"verdict": "changes_requested", "summary": "",
               "findings": [finding("blocker", file="a.py", line=3, claim="a() drops the last row")]}
        self.assertEqual(self.stop({"copilot": bug})["decision"], "block")
        pathlib.Path(self.repo, "a.py").write_text("a = 2\n" * 200)
        out = self.stop(timeout=("copilot", "agy"))          # round 2: every reviewer times out
        self.assertNotIn("decision", out)
        self.assertIn("■ not reviewed", out.get("systemMessage", ""))
        self.assertEqual([f["claim"] for f in self.session()["prior"]], ["a() drops the last row"])
        run = self.last_run()                                # the record says what the hook did
        saved = state.read_json(state.path("runs", run["run_id"], "verdict.json"))
        self.assertEqual((run["action"], saved["action"], sorted(run["failed"])), ("allow", "allow", ["agy", "copilot"]))


if __name__ == "__main__":
    unittest.main()
