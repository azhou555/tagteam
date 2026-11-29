"""A partial review closes only what it re-checked, caches nothing, and keeps the review point for a retry."""
import pathlib
import unittest
from unittest import mock

from tests.helpers import FULL, HookRig, finding, sh, state, use_toml

from tagteam import core, quota, runner, verdict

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

    def stop(self, results=None, timeout=()):
        def run_all(jobs, cfg, cwd, run_dir, deadline, on_done=None):
            self.calls.append(jobs)
            out = {r: ({"reviewer": r, "ok": r not in timeout, "timed_out": r in timeout, "duration": 240},
                       None if r in timeout else (results or {}).get(r, approve())) for r in jobs}
            for r, (meta, _) in out.items():
                on_done(r, meta)
            return out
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

    def test_one_reviewer_for_a_two_slot_tier_leaves_tests_uncovered_and_uncached(self):
        self.rig(use_toml(["copilot"]))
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


if __name__ == "__main__":
    unittest.main()
