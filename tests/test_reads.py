"""reads.json: the files a reviewer opened, from the event streams Codex (--json) and Claude (stream-json) print.

The streams in tests/fixtures/reads-*.jsonl were captured live (codex-cli 0.172.0, Claude Code 2.1.332) on a
two-file checkout, with its path replaced by {cwd}."""
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from tests.helpers import CFG, FIX  # isort: skip (sets TAGTEAM_HOME before tagteam imports)
from tagteam import runner  # noqa: E402

FINDINGS = {"verdict": "changes_requested", "summary": "s", "findings": [
    {"severity": "major", "file": "calc.py", "line": 2, "claim": "add subtracts", "evidence": "a - b",
     "suggested_fix": "a + b", "confidence": 1.0}]}


def checkout():
    cwd = tempfile.mkdtemp()
    pathlib.Path(cwd, "calc.py").write_text("def add(a, b):\n    return a - b\n")
    pathlib.Path(cwd, "main.py").write_text("from calc import add\nprint(add(1,2))\n")
    return cwd


def review(agent, stdout, cwd):
    """Run one review whose CLI prints `stdout` (Codex also writes its answer to its -o file); return
    (rec, result, reads.json or None)."""
    def spawn(argv, stdin, cwd_, timeout):
        if "-o" in argv:
            pathlib.Path(argv[argv.index("-o") + 1]).write_text(json.dumps(FINDINGS))
        return stdout, "", 0, False
    run_dir = tempfile.mkdtemp()
    with mock.patch.object(runner, "_spawn", spawn):
        rec, result = runner.run_one(agent, CFG, "P", cwd, 240, run_dir)
    found = list(pathlib.Path(run_dir).glob(f"{agent}-*/reads.json"))
    return rec, result, json.loads(found[0].read_text()) if found else None


class Reads(unittest.TestCase):
    def test_codex_commands_name_the_files_read(self):
        cwd = checkout()
        _, result, reads = review("codex", (FIX / "reads-codex.jsonl").read_text(), cwd)
        self.assertEqual(result["findings"][0]["file"], "calc.py")
        # `nl -ba calc.py && nl -ba main.py`, then `rg -n '\badd\b' .` (a directory search names no file)
        self.assertEqual(reads, {"calls": 2, "files": ["calc.py", "main.py"], "outside": []})

    def test_claude_stream_gives_findings_and_reads(self):
        cwd = checkout()
        _, result, reads = review("claude", (FIX / "reads-claude.jsonl").read_text().replace("{cwd}", cwd), cwd)
        self.assertEqual(result["findings"][0]["file"], "calc.py")       # from the closing result event
        self.assertEqual(reads, {"calls": 4, "files": ["calc.py", "main.py"], "outside": []})

    def test_a_file_outside_the_checkout_is_listed_apart(self):
        cwd, elsewhere = checkout(), os.path.join(checkout(), "calc.py")
        call = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": elsewhere}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": os.path.join(cwd, "gone.py")}}]}}
        _, _, reads = review("claude", json.dumps(call), cwd)
        self.assertEqual(reads, {"calls": 2, "files": [], "outside": [os.path.realpath(elsewhere)]})

    def test_a_read_file_quoting_quota_does_not_pause_the_reviewer(self):
        """A failed stream carries the text of every file read; only error events may say it was a quota stop."""
        cwd = checkout()
        read = {"type": "user", "message": {"content": [{"type": "tool_result", "content":
                'rec["error"] = "429 rate limit: usage limit reached"', "is_error": False}]}}
        rec, result, _ = review("claude", json.dumps(read) + "\n", cwd)
        self.assertIsNone(result)
        self.assertNotIn("quota_error", rec)


if __name__ == "__main__":
    unittest.main()
