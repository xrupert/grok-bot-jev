"""t4341s18248 (Chris, 2026-12-20 9:22 AM ET): ENG-177 budget enforce path + cheaper_lane with a green.
Staged only. Mocked API; no paid calls."""
from __future__ import annotations

import json
from unittest import mock

from src import router
from tests.test_budget_check_20261211 import BudgetBase
from tests.test_cli_harness import _fake_result
from tests.test_jevfix2_20261116 import cg, na

URGENT = ("shell_down", "urgent_primo", "stop", "pause_restore", "jev_down", "eight_am_list")
CAPS = {"Loop": 12, "default": 8}


class EnforceBase(BudgetBase):
    def setUp(self):
        super().setUp()
        bc = self.cfg["budget_check"]
        bc.update(mode="enforce", fleet_ceiling_pct=75, per_bot_cap_pct=dict(CAPS),
                  levers={"repeat": "enforce", "fleet_ceiling": "enforce", "bot_cap": "enforce"})
        self.snap(limit=10.0, bots=(("Loop", 1),))

    def levers(self, **kw):
        self.cfg["budget_check"]["levers"] = {"repeat": "log_only", "fleet_ceiling": "log_only",
                                             "bot_cap": "log_only", **kw}

    def repeat(self, n, goal="repeat me"):
        body = None
        for _ in range(n):
            body = self.go(cg(goal=goal, green="t1s2"))
        return body


class TestLeversIndependent(EnforceBase):
    def test_repeat_enforce_blocks_third_call(self):
        self.levers(repeat="enforce")
        self.assertEqual(self.repeat(2)["choice"], "proceed")
        body = self.repeat(3)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "budget_hold_repeat")
        row = self.last()
        self.assertEqual(row["acted_on"], "budget_enforce")
        self.assertEqual(row["budget_hold_reason"], "budget_hold_repeat")
        self.assertEqual(row["budget_mode"], "enforce")
        self.assertTrue(row["budget_would_hold"])

    def test_repeat_log_only_does_not_block(self):
        self.levers()
        body = self.repeat(4)
        self.assertEqual(body["choice"], "proceed")
        self.assertTrue(self.last()["budget_would_hold"])
        self.assertNotEqual(self.last().get("acted_on"), "budget_enforce")

    def test_fleet_ceiling_enforce_blocks_at_75(self):
        self.levers(fleet_ceiling="enforce")
        self.snap(limit=75.0, bots=(("Loop", 1),))
        body = self.go(cg(green="t1s2"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "budget_hold_fleet_ceiling")

    def test_fleet_ceiling_boundary_74_9_passes(self):
        self.levers(fleet_ceiling="enforce")
        self.snap(limit=74.9, bots=(("Loop", 1),))
        self.assertEqual(self.go(cg(green="t1s2"))["choice"], "proceed")

    def test_fleet_ceiling_log_only_does_not_block(self):
        self.levers(repeat="enforce")
        self.snap(limit=90.0, bots=(("Loop", 1),))
        body = self.go(cg(goal="fresh goal", green="t1s2"))
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(self.last()["budget_reasons"], ["fleet_ceiling"])

    def test_bot_cap_enforce_blocks_at_cap(self):
        self.levers(bot_cap="enforce")
        self.snap(limit=10.0, bots=(("Loop", 12),))
        body = self.go(cg(green="t1s2"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "budget_hold_bot_cap")

    def test_bot_cap_boundary_below_passes_and_default_cap(self):
        self.levers(bot_cap="enforce")
        self.snap(limit=10.0, bots=(("Loop", 11.9),))
        self.assertEqual(self.go(cg(green="t1s2"))["choice"], "proceed")
        self.snap(limit=10.0, bots=(("Tuber", 8),))
        s = cg(goal="tuber goal", green="t1s2"); s["caller"] = "Tuber"
        body = self.go(s)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "budget_hold_bot_cap")

    def test_bot_cap_log_only_does_not_block(self):
        self.levers(repeat="enforce")
        self.snap(limit=10.0, bots=(("Loop", 50),))
        self.assertEqual(self.go(cg(goal="bc", green="t1s2"))["choice"], "proceed")

    def test_master_log_only_keeps_lever_enforce_as_log_only(self):
        self.cfg["budget_check"]["mode"] = "log_only"
        body = self.repeat(4)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(self.last()["budget_lever_modes"]["repeat"], "log_only")
        self.assertEqual(self.last()["budget_mode_requested"]["repeat"], "enforce")

    def test_lever_off_is_off_under_master_enforce(self):
        self.levers(repeat="off")
        self.assertEqual(self.repeat(5)["choice"], "proceed")

    def test_master_off_turns_everything_off(self):
        self.cfg["budget_check"]["mode"] = "off"
        self.assertEqual(self.repeat(5)["choice"], "proceed")
        self.assertNotIn("budget_mode", self.last())

    def test_enforce_hold_beats_green_and_bypass_marker(self):
        self.levers(repeat="enforce")
        for _ in range(2):
            self.go(cg(goal="bypass jev repeat", green="t1s2"))
        body = self.go(cg(goal="bypass jev repeat", green="t1s2"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "budget_hold_repeat")
        self.assertTrue(self.last().get("budget_outranks_green"))

    def test_enforce_hold_makes_no_jev_call(self):
        self.levers(repeat="enforce")
        self.repeat(2)
        with mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            rc, out, _ = self.run_cli(cg(goal="repeat me", green="t1s2"))
        self.assertEqual(json.loads(out)["choice"], "hold")

    def test_needs_approval_is_held_too(self):
        self.levers(fleet_ceiling="enforce")
        self.snap(limit=80.0, bots=(("Loop", 1),))
        _, out, _ = self.call(na(green="t1s2"))
        self.assertEqual(json.loads(out)["choice"], "hold")


class TestExemptions(EnforceBase):
    def setUp(self):
        super().setUp()
        self.levers(repeat="enforce")

    def claimed(self, cls, goal):
        body = None
        for _ in range(3):
            s = cg(goal=goal, green="t1s2")
            s["context"]["exempt_class"] = cls
            body = self.go(s)
        return body

    def test_claimed_urgent_classes_do_not_exempt_under_enforce(self):
        # N2: no trusted source for these classes; a typed claim must not buy an exemption.
        for i, cls in enumerate(URGENT):
            body = self.claimed(cls, f"urgent {i}")
            self.assertEqual(body["choice"], "hold", cls)
            self.assertEqual(self.last()["budget_exempt_claimed"], cls)

    def test_non_exempt_class_is_held(self):
        self.assertEqual(self.claimed("routine_render", "plain")["choice"], "hold")

    def test_router_derived_jev_down_is_exempt(self):
        with mock.patch.object(router, "key_present", return_value=False):
            for _ in range(3):
                self.go(cg(goal="key gone", green="t1s2", action="publish"))
        row = self.last()
        # budget did not hold it; the existing jev_down path (green + publish) decides
        self.assertNotEqual(row.get("acted_on"), "budget_enforce")
        self.assertEqual(row["budget_exempt"], "router:jev_down")
        self.assertFalse(row["budget_would_hold"])
        self.assertEqual(row["choice"], "proceed")

    def test_router_jev_down_needs_class_on_list(self):
        self.cfg["budget_check"]["exemptions"] = [x for x in self.cfg["budget_check"]["exemptions"]
                                                 if x != "class:jev_down"]
        with mock.patch.object(router, "key_present", return_value=False):
            body = self.repeat(3, goal="key gone 2")
        self.assertEqual(body["choice"], "hold")

    def test_karen_caller_exemption_ignored_under_enforce(self):
        # N5
        body = None
        for _ in range(3):
            s = cg(goal="karen task", green="t1s2"); s["caller"] = "Karen"
            body = self.go(s)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(self.last()["budget_exempt_unenforced"], "caller:Karen")

    def test_approved_post_ignored_under_enforce(self):
        # N3
        body = None
        for _ in range(3):
            body = self.go(cg(goal="post it", green="t1s2", action="publish"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(self.last()["budget_exempt_unenforced"], "class:approved_post")

    def test_karen_still_exempt_on_log_only_lever(self):
        self.levers(bot_cap="enforce")
        self.cfg["budget_check"]["levers"]["repeat"] = "log_only"
        self.snap(limit=10.0, bots=(("Karen", 1),))
        for _ in range(3):
            s = cg(goal="karen log", green="t1s2"); s["caller"] = "Karen"
            self.go(s)
        self.assertEqual(self.last()["budget_exempt"], "caller:Karen")
        self.assertFalse(self.last()["budget_would_hold"])


class TestUsageStateFailures(EnforceBase):
    def test_missing_state_does_not_hold_usage_levers(self):
        self.levers(fleet_ceiling="enforce", bot_cap="enforce")
        self.state_path.unlink()
        # r2 Vet L1: under enforcing usage levers a missing snapshot fails closed
        self.assertEqual(self.go(cg(green="t1s2"))["choice"], "hold")
        self.assertEqual(self.last()["budget_hold_reason"], "budget_usage_state_invalid")

    def test_corrupt_state_does_not_hold_usage_levers(self):
        self.levers(fleet_ceiling="enforce", bot_cap="enforce")
        self.state_path.write_text("{not json")
        # r2 Vet L1
        self.assertEqual(self.go(cg(green="t1s2"))["choice"], "hold")
        self.assertEqual(self.last()["budget_hold_reason"], "budget_usage_state_invalid")

    def test_stale_state_does_not_hold_usage_levers(self):
        self.levers(fleet_ceiling="enforce", bot_cap="enforce")
        self.snap(age_h=40, limit=99.0, bots=(("Loop", 90),))
        # r2 Vet L1
        self.assertEqual(self.go(cg(green="t1s2"))["choice"], "hold")
        self.assertEqual(self.last()["budget_hold_reason"], "budget_usage_state_invalid")

    def test_repeat_still_enforces_when_state_missing(self):
        self.levers(repeat="enforce", fleet_ceiling="enforce", bot_cap="enforce")
        self.state_path.unlink()
        self.assertEqual(self.repeat(3)["choice"], "hold")


class TestCheaperLaneWithGreen(BudgetBase):
    def d(self, dtype, green, conf, action="proceed_full"):
        return router.decide_ex(dtype, green, action, conf, 0.70, 0.5)

    def test_costly_gate_green_060_steps_down(self):
        for g in ("t1s2", "t2070u"):
            self.assertEqual(self.d("costly_action_gate", g, 0.60), ("cheaper_lane", "step_down"), g)

    def test_costly_gate_green_080_proceeds(self):
        for g in ("t1s2", "t2070u"):
            self.assertEqual(self.d("costly_action_gate", g, 0.80)[0], "proceed", g)

    def test_costly_gate_green_040_asks_chris(self):
        self.assertEqual(self.d("costly_action_gate", "t1s2", 0.40), ("ask_chris", "low_confidence"))

    def test_costly_gate_green_boundaries(self):
        self.assertEqual(self.d("costly_action_gate", "t1s2", 0.50)[0], "cheaper_lane")
        self.assertEqual(self.d("costly_action_gate", "t1s2", 0.70)[0], "proceed")

    def test_costly_gate_green_cache_reuse_kept(self):
        self.assertEqual(self.d("costly_action_gate", "t1s2", 0.60, "reuse_cache")[0], "cheaper_lane")

    def test_needs_approval_green_still_proceeds_any_confidence(self):
        for g in ("t1s2", "t2070u"):
            for c in (0.40, 0.60):
                self.assertEqual(self.d("needs_approval", g, c)[0], "proceed", (g, c))

    def test_stop_retry_still_holds_with_green(self):
        self.assertEqual(self.d("costly_action_gate", "t1s2", 0.9, "stop_retry"),
                         ("hold", "green_but_stop_retry"))
        self.assertEqual(self.d("needs_approval", "t1s2", 0.9, "stop_retry"),
                         ("hold", "green_but_stop_retry"))

    def test_route_costly_gate_green_060_is_cheaper_lane(self):
        body = self.go(cg(green="t1s2"), _fake_result("coding", 0.60))
        self.assertEqual(body["choice"], "cheaper_lane")

    def test_budget_enforce_hold_applies_over_cheaper_lane(self):
        self.cfg["budget_check"].update(mode="enforce", levers={"repeat": "enforce"})
        for _ in range(2):
            self.go(cg(goal="step", green="t1s2"), _fake_result("coding", 0.60))
        body = self.go(cg(goal="step", green="t1s2"), _fake_result("coding", 0.60))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "budget_hold_repeat")
