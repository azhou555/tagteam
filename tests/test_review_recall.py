"""scripts/review_recall.py's production arm: which real findings count, where their lines land, and what is unknown."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tests.helpers import ROOT  # isort: skip (sets TAGTEAM_HOME before tagteam imports)
sys.path.insert(0, str(ROOT / "scripts"))
import review_recall as rr  # noqa: E402

BODY = [f"    value_{i} = compute_step_{i}(value_{i - 1})" for i in range(1, 11)]
EXTRA = [f"    extra_{i} = prepare_more_{i}(context)" for i in range(20)]


def git(repo, *args, when=None):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{int(when)} +0000"
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True, env=env).stdout.strip()


def commit(repo, lines, msg, when):
    pathlib.Path(repo, "f.py").write_text("\n".join(lines) + "\n")
    git(repo, "add", "f.py")
    git(repo, "commit", "-q", "-m", msg, when=when)
    return git(repo, "rev-parse", "HEAD")


class Production(unittest.TestCase):
    """A repo where line 5 goes bad, a later review snapshot has 20 lines inserted above it, and then a fix."""

    def setUp(self):
        now = time.time()
        self.repo = os.path.realpath(tempfile.mkdtemp())
        git(self.repo, "init", "-q", "-b", "main")
        commit(self.repo, BODY, "base", now - 3000)
        bad = BODY[:4] + ["    value_5 = compute_step_5(value_3)"] + BODY[5:]
        intro = commit(self.repo, bad, "intro", now - 2000)
        self.bad, self.now = bad, now
        self.snapshot(EXTRA + bad)                                          # what a real review saw
        fix = commit(self.repo, BODY, "fix", now + 1000)
        self.case = {"intro": intro, "fix": fix, "truth": [{"file": "f.py", "start": 5, "end": 5}]}
        self.runs = pathlib.Path(tempfile.mkdtemp(), "state", "runs")
        self.records = []
        rr._SNAPSHOTS.clear()

    def snapshot(self, lines):
        """An unreachable tagteam-review commit of f.py, as tagteam leaves one."""
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-q", "--detach")
        sha = commit(self.repo, lines, "tagteam-review", self.now - 1000)
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        return sha

    def run_dir(self, name, line, record, verdict=True, prompt=True, raw=None, request=None, findings=True):
        d = self.runs / (time.strftime("%Y%m%dT%H%M%S") + f"-{name}")
        (d / "codex-x").mkdir(parents=True)
        (d / "request.json").write_text(json.dumps({"repo": self.repo, **(request or {})}))
        f = {"severity": "major", "file": "f.py", "line": line, "claim": f"{name} claim", "reviewer": "codex"}
        if verdict:
            (d / "verdict.json").write_text(json.dumps({"action": "block", "blocking": [f] if findings else [],
                                                        "suggestions": [], "advisory": []}))
        if prompt:
            (d / "codex-x" / "prompt.txt").write_text("### f.py (modified, 20 lines changed)\n" +
                                                       "\n".join("+" + l for l in EXTRA) + "\n")
        if raw is not None:
            (d / "codex-x" / "result.json").write_text(json.dumps({"result": {"findings": [{**f, "line": raw}]}}))
        self.records.append({"run_id": d.name, **record})
        (self.runs.parent / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in self.records))

    def findings(self):
        return rr.production(self.case, self.runs, self.repo)["result"]["findings"]

    def test_a_snapshot_line_is_renumbered_into_the_introducing_commit(self):
        self.run_dir("seen", 25, {"action": "block"})          # line 25 in the snapshot is line 5 at intro
        [f] = self.findings()
        self.assertEqual(f["line_at_intro"], 5)
        self.assertTrue(f["cand"])

    def test_a_far_line_stays_out_and_a_gone_snapshot_goes_to_the_judge(self):
        self.run_dir("far", 40, {"action": "block"})           # line 20 at intro: outside the window
        self.run_dir("lost", 40, {"action": "block"}, prompt=False)
        far, lost = sorted(self.findings(), key=lambda f: f["claim"])
        self.assertEqual((far["line_at_intro"], far["cand"]), (20, False))
        self.assertTrue(lost["cand"])

    def test_only_finished_verdicts_count(self):
        self.run_dir("final", 25, {"action": "block"}, raw=25)
        self.run_dir("stopped", 25, {"action": "allow", "reason": rr.core.STOPPED, "stopped_reviewers": ["codex"]},
                     verdict=False, raw=25)
        self.run_dir("interrupted", 25, {"action": "allow", "reason": "interrupted"})
        self.assertEqual([f["claim"] for f in self.findings()], ["final claim"])

    def test_no_readable_verdict_is_unknown_but_an_empty_verdict_is_a_miss(self):
        self.run_dir("elsewhere", 25, {"action": "block"}, request={"repo": tempfile.mkdtemp()})
        self.assertIsNone(rr.production(self.case, self.runs, self.repo))
        self.run_dir("clean", 25, {"action": "allow"}, findings=False)
        self.assertEqual(self.findings(), [])

    def test_tied_snapshots_go_to_the_judge_unless_the_run_names_one(self):
        other = self.snapshot(EXTRA + EXTRA[:5] + self.bad)       # holds the prompt's lines too: a tie
        self.run_dir("tie", 30, {"action": "block"})
        self.run_dir("named", 30, {"action": "block"}, request={"snapshot": other})
        named, tie = sorted(self.findings(), key=lambda f: f["claim"])
        self.assertEqual((tie["line_at_intro"], tie["cand"]), (None, True))
        self.assertEqual((named["line_at_intro"], named["cand"]), (5, True))

    def test_missing_history_and_unjudged_candidates_are_unknown(self):
        self.assertIsNone(rr.production(self.case, self.runs / "nowhere", self.repo))
        c = {**self.case, "id": "x"}
        f = {"file": "f.py", "line": 5, "claim": "c"}
        unjudged = rr.outcome(c, {"meta": {}, "result": {"findings": [f]}}, {})
        judged = rr.outcome(c, {"meta": {}, "result": {"findings": [f]}}, {id(f): {"same": False}})
        self.assertIsNone(unjudged["caught"])
        self.assertIs(judged["caught"], False)
        per = {("x", "prod-1"): rr.outcome(c, None, {}), ("y", "prod-1"): judged}
        self.assertEqual([k["id"] for k in rr.unflagged([c, {"id": "y"}], per)], ["y"])

    def test_a_lost_snapshot_and_a_lookalike_path(self):
        self.run_dir("gone", 25, {"action": "block"}, request={"snapshot": "0" * 40})
        [f] = self.findings()
        self.assertEqual((f["line_at_intro"], f["cand"]), (None, True))         # the judge decides
        v = self.runs / self.records[0]["run_id"] / "verdict.json"
        v.write_text(v.read_text().replace('"f.py"', '"my_f.py"'))
        self.assertNotIn("cand", self.findings()[0])


class Replay(unittest.TestCase):
    """mine, run and score on a small repo; only the reviewer and judge processes are faked."""

    def setUp(self):
        self.repo = os.path.realpath(tempfile.mkdtemp())
        self.out = pathlib.Path(tempfile.mkdtemp())
        git(self.repo, "init", "-q", "-b", "main")
        commit(self.repo, BODY, "base", 1000)
        self.intro = commit(self.repo, BODY[:4] + ["    value_5 = compute_step_5(value_3)"] + BODY[5:], "intro", 2000)
        self.fix = commit(self.repo, BODY, "fix: step 5", 3000)
        for p in (mock.patch.object(rr, "ROOT", pathlib.Path(self.repo)), mock.patch.object(rr, "print", create=True),
                  mock.patch.object(rr, "REAL_RUNS", self.out / "none"),
                  mock.patch.object(rr.router.harnesses, "detected", return_value={"codex", "claude"})):
            p.start()
            self.addCleanup(p.stop)

    def test_only_removed_lines_are_blamed(self):
        self.assertEqual(rr.removed_lines(self.fix), {"f.py": [5]})
        inserted = commit(self.repo, BODY[:3] + EXTRA + BODY[3:], "fix: insert", 4000)
        pathlib.Path(self.repo, "new.py").write_text("x = 1\n")
        git(self.repo, "add", "new.py")
        git(self.repo, "commit", "-q", "-m", "fix: new file")
        self.assertEqual((rr.removed_lines(inserted), rr.removed_lines("HEAD")), ({}, {}))
        rr.mine(self.out)
        self.assertEqual([c["fix"] for c in json.loads((self.out / "cases.json").read_text())], [self.fix])

    def test_run_sends_a_lone_reviewer_every_check_and_reports_a_crash(self):
        rr.mine(self.out)
        prompts = []

        def run_one(agent, cfg, prompt, cwd, deadline, run_dir):
            prompts.append(prompt)
            pathlib.Path(run_dir, f"{agent}-x").mkdir()
            return {"duration": 1}, {"findings": []}
        real = rr.config.load()
        real["review"]["per_change"]["small"] = 2
        with mock.patch.object(rr.config, "load", return_value=real), mock.patch.object(rr.runner, "run_one", run_one):
            for variant in "ABC":
                rr.run(self.out, variant, 1, "codex", None, 1)
        lens = rr.runner.RUBRICS["lens"]
        self.assertEqual([[k for k in lens if lens[k] in p] for p in prompts], [["correctness", "tests"]] * 3)
        self.assertEqual([rr.HISTORY_HEAD in p for p in prompts], [False, True, False])
        for section, key, value in (("review", "max_diff_chars", 10), ("review", "ignore", ["*.py"]),
                                    ("classify", "risk", ["f.py"])):
            other = {**real, section: {**real[section], key: value}}
            with self.subTest(key), mock.patch.object(rr.config, "load", return_value=other), \
                    self.assertRaisesRegex(SystemExit, "use a fresh OUT"):
                rr.run(self.out, "B", 2, "codex", None, 1)
        source = rr.inspect.getsource

        for module, old, new in ((rr.runner, "max_chars // n_arts", "max_chars"),        # how diffs are cut
                                 (rr, "^(docs|tasks)/", "^(docs)/")):                    # which notes B shows
            def edited(obj):
                return source(obj).replace(old, new) if obj is module else source(obj)
            self.assertNotEqual(edited(module), source(module))
            with self.subTest(old), mock.patch.object(rr.config, "load", return_value=real), \
                    mock.patch.object(rr.inspect, "getsource", edited), self.assertRaisesRegex(SystemExit, "use a fresh OUT"):
                rr.run(self.out, "B", 2, "codex", None, 1)
        self.assertEqual(len(prompts), 3)
        with mock.patch.object(rr.config, "load", return_value=real), mock.patch.object(rr.runner, "run_one", side_effect=TypeError("boom")), \
                self.assertRaisesRegex(SystemExit, "1 of 1 .*boom"):
            rr.run(self.out, "A", 1, "claude", None, 1)

    def test_a_resume_with_another_git_diff_setting_needs_a_fresh_out(self):
        rr.mine(self.out)

        def run_one(agent, cfg, prompt, cwd, deadline, run_dir):
            pathlib.Path(run_dir, f"{agent}-x").mkdir()
            return {"duration": 1}, {"findings": []}
        conf = self.out / "gitconfig"
        with mock.patch.object(rr.runner, "run_one", run_one), mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(conf)):
            conf.write_text("")
            rr.run(self.out, "A", 1, "codex", None, 1)
            conf.write_text("[diff]\n\tcontext = 0\n")
            with self.assertRaisesRegex(SystemExit, "use a fresh OUT"):
                rr.run(self.out, "B", 1, "codex", None, 1)
            conf.write_text("")
            rr.run(self.out, "B", 1, "codex", None, 1)

    def test_a_git_diff_setting_changed_mid_run_saves_nothing_under_the_pinned_prompt(self):
        rr.mine(self.out)
        conf, sent = self.out / "gitconfig", []
        conf.write_text("")

        def run_one(agent, cfg, prompt, cwd, deadline, run_dir):
            sent.append(prompt)
            pathlib.Path(run_dir, f"{agent}-x").mkdir()
            conf.write_text("[diff]\n\tcontext = 0\n")
            return {"duration": 1}, {"findings": []}
        with mock.patch.object(rr.runner, "run_one", run_one), \
                mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(conf)), \
                self.assertRaisesRegex(SystemExit, "1 of 2 .*prompt changed"):
            rr.run(self.out, "A", 2, "codex", None, 1)
        self.assertEqual((len(sent), len(list(self.out.glob("*/A-codex-*/result.json")))), (1, 1))

    def test_equal_findings_are_judged_once(self):
        rr.mine(self.out)
        f = {"severity": "major", "file": "f.py", "line": 5, "claim": "c", "evidence": "e", "suggested_fix": "s"}
        for s, fix in (("A-codex-1", "s"), ("A-codex-2", "s"), ("B-codex-1", "other")):
            rr.state.write_json(self.out / self.intro[:7] / s / "result.json", {
                "meta": {"duration": 1}, "result": {"findings": [{**f, "suggested_fix": fix}]}, "reads": None, "work": "w"})
        with mock.patch.object(rr, "judge", return_value={"same": True, "reason": ""}) as judge, \
                mock.patch.object(rr, "production", return_value=None):
            rr.score(self.out, 4)
        self.assertEqual(judge.call_count, 2)
        self.assertEqual((self.out / "candidates.md").read_text().count("SAME"), 3)

    def test_the_decision_rule_needs_every_review_finished_and_judged(self):
        cases = [{"id": str(i), "intro": "i", "intro_subject": "", "truth": []} for i in range(3)]
        slots = [f"{v}-codex-{r}" for v in "AB" for r in (1, 2, 3)]

        def ok(caught, unjudged=0):
            return {"ok": True, "caught": caught, "unjudged": unjudged, "other": 1, "duration": 1}
        full = {(c["id"], s): ok(s[0] == "B") for c in cases for s in slots}
        full.update({(c["id"], "prod-1"): rr.outcome(c, None, {}) for c in cases})
        failed = {"ok": False, "caught": None}

        def report(per):
            rr.report(self.out, cases, ["prod-1"] + slots, per)
            return (self.out / "report.md").read_text()
        self.assertIn("**fires**", report(full))
        for gap in ({(c["id"], s): failed for c in cases for s in slots[:3]}, {("0", "A-codex-2"): failed},
                    {("0", "B-codex-1"): ok(True, unjudged=1)}):
            text = report({**full, **gap})
            self.assertIn("**not evaluated**", text)
            self.assertNotIn("fires**", text)
        slots += [f"B-codex-{r}" for r in (4, 5, 6)]                 # extra reps don't move the decision
        self.assertIn("**fires**", report({**full, **{(c["id"], s): ok(False) for c in cases for s in slots[6:]}}))
        slots[:] = slots[:3]                                         # B never ran: still says what is missing
        self.assertIn("Complete: A 9 of 9, B 0 of 9", report({k: v for k, v in full.items() if k[1][0] != "B"}))

    def test_a_rerun_retries_only_quota_failures(self):
        rr.mine(self.out)
        ran = []

        def run_one(agent, cfg, prompt, cwd, deadline, run_dir):
            ran.append(pathlib.Path(run_dir).name)
            pathlib.Path(run_dir, f"{agent}-{len(ran)}").mkdir()
            if len(ran) == 2:
                return {"duration": 1, "quota_error": True}, None
            return {"duration": 1}, {"findings": []}
        with mock.patch.object(rr.runner, "run_one", run_one):
            for _ in range(3):
                rr.run(self.out, "A", 2, "codex", None, 1)
        self.assertEqual(ran, ["A-codex-1", "A-codex-2", "A-codex-2"])
        saved = json.loads((self.out / self.intro[:7] / "A-codex-2" / "result.json").read_text())
        self.assertEqual(saved["result"], {"findings": []})

    def test_no_decision_from_results_that_are_not_pinned(self):
        rr.mine(self.out)

        def run_one(agent, cfg, prompt, cwd, deadline, run_dir):
            pathlib.Path(run_dir, f"{agent}-x").mkdir()
            return {"duration": 1}, {"findings": []}
        with mock.patch.object(rr.runner, "run_one", run_one):
            for variant in "AB":
                rr.run(self.out, variant, 3, "codex", None, 1)

        def report():
            with mock.patch.object(rr, "production", return_value=None):
                rr.score(self.out, 1)
            return (self.out / "report.md").read_text()
        self.assertIn("**does not fire**", report())
        cases, manifest = self.out / "cases.json", self.out / "manifest.json"
        text, pinned = cases.read_text(), json.loads(manifest.read_text())
        cases.write_text(text + "\n")
        self.assertIn("**not evaluated**. cases.json changed", report())
        cases.write_text(text)
        manifest.write_text(json.dumps({k: v for k, v in pinned.items() if k != "settings"}))
        self.assertIn("**not evaluated**. OUT has no manifest", report())
        manifest.write_text(json.dumps(pinned))
        self.assertIn("**does not fire**", report())
        saved = self.out / self.intro[:7] / "B-codex-2" / "result.json"
        result = json.loads(saved.read_text())
        for prompt in (None, "another"):                 # saved before prompts were checked; not the pinned one
            saved.write_text(json.dumps({**result, "prompt": prompt}))
            self.assertIn("**not evaluated**. a review's prompt", report())

    def test_out_is_found_after_flags_with_values(self):
        self.assertEqual(rr.parse_args(["run", "--variant", "B", "OUT"]).out, pathlib.Path("OUT"))


if __name__ == "__main__":
    unittest.main()
