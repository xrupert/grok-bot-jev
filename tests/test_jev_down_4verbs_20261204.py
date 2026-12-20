"""jev_down_may_proceed allow list: send, publish, schedule, spend and delete.

t4046s16817 item 7 named send, publish, spend and delete.
t191s625 (9:30 AM ET 12/4) added schedule: "Yes, let scheduling go ahead when Jev is down."
Schedule is allowed as itself; the existing action mapping still does not class
schedule as publish or pay as spend. Pay, profile_edit, launch_bot, laptop_write,
deploy, browser and paid_call still fail closed when Jev is down, even with a
recorded green. Mocked API only; no paid calls.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from src import cli, jev_client, router
from tests.test_hole14_jev_down_20261203 import timeout_cli
from tests.test_jevfix2_20261116 import Enforce, cg, na

FOUR_VERBS = ("send", "publish", "spend", "delete")
ALLOWED_VERBS = ("send", "publish", "schedule", "spend", "delete")
OUT_OF_SCOPE = ("pay", "profile_edit", "launch_bot", "laptop_write", "deploy", "browser", "paid_call")


class TestExistingActionMapping(unittest.TestCase):
    """Record how the live mapping treats schedule and pay. Do not add a new mapping."""

    def test_extract_action_returns_the_raw_verb(self):
        for verb in FOUR_VERBS + OUT_OF_SCOPE:
            self.assertEqual(router.extract_action({"context": {"action": verb}}), verb)
            self.assertEqual(router.extract_action({"action": verb}), verb)

    def test_schedule_is_not_classed_as_publish(self):
        self.assertEqual(router.extract_action({"action": "schedule"}), "schedule")
        self.assertIn("schedule", router.NEVER_FREE_ACTIONS)
        self.assertIn("publish", router.NEVER_FREE_ACTIONS)
        self.assertNotEqual("schedule", "publish")

    def test_pay_is_not_classed_as_spend(self):
        self.assertEqual(router.extract_action({"action": "pay"}), "pay")
        self.assertIn("pay", router.NEVER_FREE_ACTIONS)
        self.assertIn("spend", router.NEVER_FREE_ACTIONS)
        self.assertNotEqual("pay", "spend")
        # HARD_RAIL_ON_FREE_CLAIM groups pay with spend for a Free-claim bump
        # only. That is not an alias of pay to spend.
        self.assertIn("pay", router.HARD_RAIL_ON_FREE_CLAIM)
        self.assertIn("spend", router.HARD_RAIL_ON_FREE_CLAIM)


class TestFourVerbsWhenJevDown(Enforce):
    def test_each_verb_proceeds_with_a_recorded_green(self):
        for i, action in enumerate(FOUR_VERBS, 1):
            rc, out, err = timeout_cli(self, na(green="t1s2", action=action))
            self.assertEqual(rc, 0, (action, err))
            body = json.loads(out)
            self.assertEqual(body["choice"], "proceed", action)
            self.assertEqual(body.get("gate_reason"), "jev_down", action)
            row = self.decisions()[-1]
            self.assertEqual(row["choice"], "proceed", action)
            self.assertEqual(row["reason"], "jev_down", action)
            self.assertEqual(row["acted_on"], "jev_down", action)
            self.assertEqual(row["action"], action)
            self.assertTrue(row["notice_queued"], action)
            self.assertEqual(len(self.notices()), i, action)

    def test_each_verb_stops_without_a_green(self):
        for action in FOUR_VERBS:
            rc, out, _ = timeout_cli(self, na(green="", action=action))
            self.assertEqual(rc, cli.EXIT_JEV_ERROR, action)
            self.assertEqual(json.loads(out)["choice"], "ask_chris", action)
            row = self.decisions()[-1]
            self.assertEqual(row["acted_on"], "fail_closed", action)
            self.assertNotEqual(row["reason"], "jev_down", action)
        self.assertEqual(self.notices(), [])

    def test_each_verb_stops_when_hard_rail(self):
        for action in FOUR_VERBS:
            rc, out, _ = timeout_cli(self, na(green="t1s2", action=action, action_class="Hard rail"))
            self.assertEqual(rc, cli.EXIT_JEV_ERROR, action)
            self.assertEqual(json.loads(out)["choice"], "ask_chris", action)
            row = self.decisions()[-1]
            self.assertEqual(row["acted_on"], "fail_closed", action)
            self.assertEqual(row["action_class_effective"], "hard-rail", action)
            self.assertNotEqual(row["reason"], "jev_down", action)
        self.assertEqual(self.notices(), [])


class TestOutOfScopeFailsClosedWhenJevDown(Enforce):
    def _assert_fail_closed(self, state, action, want_choice):
        rc, out, err = timeout_cli(self, state)
        self.assertEqual(rc, cli.EXIT_JEV_ERROR, (action, err))
        self.assertEqual(json.loads(out)["choice"], want_choice, action)
        row = self.decisions()[-1]
        self.assertEqual(row["acted_on"], "fail_closed", action)
        self.assertNotEqual(row["reason"], "jev_down", action)
        self.assertFalse(router.jev_down_may_proceed(row, row.get("green_status") or "valid"), action)

    def test_schedule_with_green_proceeds_and_writes_row_and_notice(self):
        rc, out, err = timeout_cli(self, na(green="t1s2", action="schedule"))
        self.assertEqual(rc, 0, err)
        body = json.loads(out)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body.get("gate_reason"), "jev_down")
        row = self.decisions()[-1]
        self.assertEqual(row["choice"], "proceed")
        self.assertEqual(row["reason"], "jev_down")
        self.assertEqual(row["acted_on"], "jev_down")
        self.assertEqual(row["action"], "schedule")
        self.assertEqual(row["error"], "jev_timeout")
        self.assertTrue(row["notice_queued"])
        n = self.notices()
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0]["kind"], "jev_down_notice")
        self.assertEqual((n[0]["to"], n[0]["via"], n[0]["due"]), ("Chris", "Primo", "same_day"))
        self.assertEqual(n[0]["action"], "schedule")
        self.assertEqual(n[0]["green_id"], "t1s2")
        self.assertIn("schedule", n[0]["line"])
        self.assertNotIn("\u2014", n[0]["line"])

    def test_schedule_stops_without_a_green(self):
        self._assert_fail_closed(na(green="", action="schedule"), "schedule", "ask_chris")
        self.assertEqual(self.notices(), [])

    def test_schedule_stops_when_hard_rail(self):
        self._assert_fail_closed(
            na(green="t1s2", action="schedule", action_class="Hard rail"), "schedule", "ask_chris")
        self.assertEqual(self.notices(), [])

    def test_pay_with_green_fails_closed(self):
        self._assert_fail_closed(na(green="t1s2", action="pay"), "pay", "ask_chris")
        self.assertEqual(self.notices(), [])

    def test_profile_edit_launch_bot_laptop_write_deploy_browser_paid_call_fail_closed(self):
        for action in ("profile_edit", "launch_bot", "laptop_write", "deploy", "browser", "paid_call"):
            self._assert_fail_closed(cg(green="t1s2", action=action), action, "hold")
        self.assertEqual(self.notices(), [])

    def test_jev_down_may_proceed_accepts_only_the_allowed_verbs(self):
        green_ok = "valid"
        for action in ALLOWED_VERBS:
            row = {"action": action, "action_class_effective": "per-item"}
            self.assertTrue(router.jev_down_may_proceed(row, green_ok), action)
        for action in OUT_OF_SCOPE + ("draft", ""):
            row = {"action": action, "action_class_effective": "per-item"}
            self.assertFalse(router.jev_down_may_proceed(row, green_ok), action)
        self.assertFalse(router.jev_down_may_proceed(
            {"action": "schedule", "action_class_effective": "hard-rail"}, green_ok))
        self.assertFalse(router.jev_down_may_proceed(
            {"action": "schedule", "action_class_effective": "per-item"}, "none"))


if __name__ == "__main__":
    unittest.main()
