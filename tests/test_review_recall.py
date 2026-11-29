"""scripts/review_recall.py's production arm: which real findings count, where their lines land, and what is unknown."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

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


if __name__ == "__main__":
    unittest.main()
