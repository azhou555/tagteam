"""Harnesses that can't show a notice (Copilot, agy, OpenCode 2.x): a turn problem or a failed hook reaches the
desktop instead, at most once an hour per session, and the once-a-day needs-you notice isn't spent on them."""
import dataclasses
import io
import pathlib
import unittest
from unittest import mock

from tests.helpers import DESKTOP, HookRig, state, use_toml, write_user_config  # isort: skip
from tagteam import core, desktop, doctor, harnesses, health, runner  # noqa: E402
from tagteam.harnesses import opencode  # noqa: E402

NEED = {"reviewers": {"agy": {"status": "needs_you", "reason": "not logged in → log in to agy"}}}


class NoticeLess(HookRig, unittest.TestCase):
    def setUp(self):
        self.rig(use_toml(["claude", "agy"]))
        self.n = 0

    def tearDown(self):
        self.unrig()

    def turn(self, agent="copilot", timeout=(), **extra):
        start, stop = (("turn-start", "turn-end") if agent in ("copilot", "opencode") else ("x", "x"))
        sid = {"copilot": {"sessionId": "c1"}, "opencode": {"sessionID": "o1"}}.get(agent) or {
            "hook_event_name": "UserPromptSubmit", "session_id": "s1"}
        self.run_hook(agent, start, {**sid, "cwd": self.repo, "prompt": "write code", **extra})
        self.n += 1
        pathlib.Path(self.repo, "c.py").write_text(f"z = {self.n}\n" * 20)

        def run_all(jobs, cfg, cwd, run_dir, deadline, on_done=None):
            self.calls.append(jobs)
            return {r: ({"reviewer": r, "ok": r not in timeout, "timed_out": r in timeout, "duration": 240},
                        None if r in timeout else {"verdict": "approve", "summary": "", "findings": []}) for r in jobs}
        stop_sid = {**sid, "hook_event_name": "Stop"} if agent == "claude" else sid
        with mock.patch.object(runner, "run_all", run_all):
            return self.run_hook(agent, stop, {**stop_sid, "cwd": self.repo, **extra})

    def test_a_turn_problem_goes_to_the_desktop_once_an_hour(self):
        self.assertEqual(self.turn(timeout=("claude",)), {})
        self.assertEqual(DESKTOP, ["■ not reviewed: claude timed out (240s)"])
        self.turn(timeout=("claude",))
        self.assertEqual(len(DESKTOP), 1)                    # the same session again within the hour

    def test_a_pass_raises_nothing(self):
        self.assertEqual(self.turn(), {})
        self.assertEqual(DESKTOP, [])

    def test_the_needs_you_notice_is_not_spent_where_it_cant_show(self):
        health.save(NEED)
        self.turn()
        self.assertNotIn("noticed", health.load())           # Copilot showed nothing, so nothing is stamped
        out = self.turn(agent="claude", timeout=("agy",))    # Claude shows its turn problem, and the notice with it
        self.assertIn("▲ agy: not logged in → log in to agy", out["systemMessage"])
        self.assertIn("agy", health.load()["noticed"])

    def test_opencode_2_is_notice_less_and_1_is_not(self):
        self.turn(agent="opencode", timeout=("claude",), major=2)
        self.assertEqual(DESKTOP, ["■ not reviewed: claude timed out (240s)"])
        DESKTOP.clear()
        out = self.turn(agent="opencode", timeout=("claude",), major=1)   # 1.x: its toast shows the notice
        self.assertEqual(out["systemMessage"], "[tagteam] ■ not reviewed: claude timed out (240s)")
        self.assertEqual(DESKTOP, [])

    def test_an_opencode_plugin_too_old_to_say_its_version_gets_the_desktop(self):
        self.turn(agent="opencode", timeout=("claude",))         # no `major`: maybe 2.x, so the safe side
        self.assertEqual(DESKTOP, ["■ not reviewed: claude timed out (240s)"])
        opencode.PATH.parent.mkdir(parents=True, exist_ok=True)
        opencode.PATH.write_text(opencode.render("/opt/bin/tagteam", 600).replace(", major: 1", "")
                                 .replace(", major: 2", "").replace("major: 1", "").replace("major: 2", ""))
        with mock.patch.object(harnesses, "detected", return_value=list(harnesses.ALL)):
            self.assertIn("▲ plugin too old to report its OpenCode version, so notices go to the desktop → tagteam "
                          "install", self.doctor())
            opencode.PATH.write_text(opencode.render("/opt/bin/tagteam", 600))
            self.assertNotIn("plugin too old", self.doctor())

    def test_a_failed_notification_does_not_use_up_the_hour(self):
        with mock.patch.object(desktop, "SEND", return_value=False):
            self.assertFalse(desktop.alert("copilot", "c1", "x"))
        self.assertTrue(desktop.alert("copilot", "c1", "y"))
        self.assertFalse(desktop.alert("copilot", "c1", "z"))
        self.assertEqual(DESKTOP, ["y"])

    def test_a_background_problem_is_raised_and_no_notice_is_left_behind(self):
        self.unrig()
        self.rig(use_toml(["claude", "agy"]), small_blocks=False)
        self.turn(timeout=("claude",))
        self.assertEqual(DESKTOP, ["■ not reviewed: claude timed out (240s)"])
        self.assertNotIn("notice", state.read_json(state.path("sessions", "copilot-c1.json")))

    def test_a_hook_that_fails_before_any_run_is_raised(self):
        with mock.patch.dict(core.HANDLERS, {"turn-end": mock.Mock(side_effect=RuntimeError("boom"))}):
            self.assertEqual(self.turn(agent="claude"),
                             {"systemMessage": "[tagteam] ■ not reviewed: hook error, see tagteam.log"})
            self.assertEqual(DESKTOP, [])            # said in the agent, so not again on the desktop
            self.run_hook("copilot", "turn-end", {"sessionId": "c8", "cwd": self.repo})
        self.assertEqual(DESKTOP, ["■ not reviewed: hook error, see tagteam.log"])
        DESKTOP.clear()
        with mock.patch.dict(core.HANDLERS, {"turn-start": mock.Mock(side_effect=RuntimeError("boom"))}):
            self.assertEqual(self.run_hook("claude", "x", self.claude("UserPromptSubmit", prompt="x")), {})
        self.assertEqual(DESKTOP, ["■ claude hook failed, so this turn may not be reviewed → see tagteam.log"])
        DESKTOP.clear()
        write_user_config("[[[")
        self.run_hook("copilot", "turn-end", {"sessionId": "c9", "cwd": self.repo})
        self.assertEqual(DESKTOP, ["■ not reviewed: config error, see tagteam.log"])

    def doctor(self):
        out = io.StringIO()
        offline = {n: dataclasses.replace(h, logged_in=lambda: True, hook_trust=None) for n, h in harnesses.ALL.items()}
        with mock.patch("sys.stdout", out), mock.patch.dict(harnesses.ALL, offline):   # no real credential files
            doctor.run(False, False)
        return out.getvalue()

    def test_doctor_names_needs_you_items_no_agent_has_shown(self):
        health.save(NEED)
        self.assertIn("▲ no agent has shown you these yet: agy", self.doctor())
        health.notice()
        self.assertNotIn("no agent has shown you", self.doctor())


if __name__ == "__main__":
    unittest.main()
