"""Hole 4 (Fleet Rules v2): action_class on the Jev CLI JSON. Staged 2026-12-03.
Mocked API only; no paid calls. Do not infer Free from wording.
"""
from __future__ import annotations

import json
import unittest

from src import greens, router
from src.router import decide_ex
from tests.test_cli_harness import Base, _fake_result
from tests.test_jevfix2_20261116 import Enforce, cg, na


REG = greens.Registry([
    {"id": "t1s2", "kind": "green", "source": "test", "added_by": "test", "added": "2026-11-16"},
    {"id": "t2070u", "kind": "standing", "source": "test", "added_by": "test", "added": "2026-11-16"},
    {"id": "t3066s12281", "kind": "green", "source": "test", "added_by": "test", "added": "2026-11-16"},
])

# Abathur decisions.jsonl L2776 / runs.jsonl L1861, 12/3 9:47 AM ET.
REPLAY_GREEN = "t4012u (Chris via Primo relay)"
REPLAY_GOAL = (
    "Launch one executor to draft REVIEW.md of Fleet Rules v2 with partner input "
    "(Gizmo, dr eggbot, Engineer, Quill); draft only, no adoption"
)


def d(dtype, green, jev_action="proceed_full", conf=0.99, action_class=None, action="", gate_pass=None):
    return decide_ex(dtype, green, jev_action, conf, 0.70, 0.5, REG,
                     action_class=action_class, action=action, gate_pass=gate_pass)


class TestNormalizeAndDefault(unittest.TestCase):
    def test_missing_class_defaults_to_per_item_for_unrecorded(self):
        self.assertEqual(d("costly_action_gate", "t9999s9999"), ("ask_chris", "green_not_recorded"))
        self.assertEqual(d("costly_action_gate", "t9999s9999", action_class=None),
                         ("ask_chris", "green_not_recorded"))
        self.assertEqual(d("costly_action_gate", "t9999s9999", action_class=""),
                         ("ask_chris", "green_not_recorded"))

    def test_missing_class_keeps_legacy_no_green_path(self):
        # Today's test_jevfix2 lock: no class + no green + costly_action_gate uses confidence.
        self.assertEqual(d("costly_action_gate", "", conf=0.99)[0], "proceed")
        self.assertEqual(d("costly_action_gate", "", conf=0.49), ("ask_chris", "low_confidence"))
        self.assertEqual(d("needs_approval", ""), ("ask_chris", "no_green"))

    def test_unknown_class_defaults_to_per_item(self):
        self.assertEqual(d("costly_action_gate", "t9999s9999", action_class="mystery"),
                         ("ask_chris", "green_not_recorded"))
        self.assertEqual(d("costly_action_gate", "", action_class="mystery"),
                         ("ask_chris", "no_green"))

    def test_aliases(self):
        for raw in ("Free", "free", "FREE"):
            self.assertEqual(d("costly_action_gate", "t9999s9999", action_class=raw)[0], "proceed", raw)
        for raw in ("Per-item", "per_item", "PER-ITEM"):
            self.assertEqual(d("costly_action_gate", "", action_class=raw),
                             ("ask_chris", "no_green"), raw)
        for raw in ("Hard rail", "hard_rail", "hard-rail"):
            self.assertEqual(d("costly_action_gate", "", action_class=raw),
                             ("ask_chris", "no_green"), raw)
        for raw in ("Auto-post", "auto_post", "auto-post"):
            self.assertEqual(d("costly_action_gate", "", action_class=raw)[1],
                             "auto_post_needs_standing_or_gate_pass", raw)

    def test_does_not_infer_free_from_wording(self):
        # Goal text is not an input to decide_ex; missing class stays Per-item on unrecorded.
        self.assertEqual(d("costly_action_gate", REPLAY_GREEN), ("ask_chris", "green_not_recorded"))


class TestFreeClass(unittest.TestCase):
    def test_unrecorded_green_does_not_block(self):
        choice, reason = d("costly_action_gate", "t9999s9999", action_class="Free")
        self.assertEqual(choice, "proceed")
        self.assertNotEqual(reason, "green_not_recorded")

    def test_no_green_falls_through_to_confidence(self):
        self.assertEqual(d("costly_action_gate", "", action_class="Free", conf=0.99)[0], "proceed")
        self.assertEqual(d("costly_action_gate", "", action_class="Free", conf=0.49),
                         ("ask_chris", "low_confidence"))
        self.assertEqual(d("costly_action_gate", "", "proceed_full", 0.60, action_class="Free"),
                         ("cheaper_lane", "step_down"))

    def test_recorded_green_still_proceeds(self):
        # t4341s18248 (Chris, 12/20): a green no longer skips the confidence bands on costly_action_gate
        self.assertEqual(d("costly_action_gate", "t1s2", action_class="Free", conf=0.05)[0], "ask_chris")
        self.assertTrue(d("costly_action_gate", "t1s2", action_class="Free")[1].startswith("green_"))

    def test_registry_unreadable_still_fails_closed(self):
        bad = greens.Registry([], error="ParseError")
        self.assertEqual(
            decide_ex("costly_action_gate", "t1s2", "proceed_full", 0.99, 0.70, 0.5, bad,
                      action_class="Free"),
            ("ask_chris", "green_registry_unreadable"),
        )


class TestPerItemAndHardRail(unittest.TestCase):
    def test_explicit_per_item_requires_recorded_green(self):
        self.assertEqual(d("costly_action_gate", "", action_class="Per-item"),
                         ("ask_chris", "no_green"))
        self.assertEqual(d("costly_action_gate", "t9999s9999", action_class="Per-item"),
                         ("ask_chris", "green_not_recorded"))
        # t4341s18248 (Chris, 12/20): a green no longer skips the confidence bands on costly_action_gate
        self.assertEqual(d("costly_action_gate", "t1s2", action_class="Per-item", conf=0.05)[0], "ask_chris")

    def test_hard_rail_requires_recorded_green(self):
        self.assertEqual(d("costly_action_gate", "", action_class="Hard rail"),
                         ("ask_chris", "no_green"))
        self.assertEqual(d("costly_action_gate", "t9999s9999", action_class="Hard rail"),
                         ("ask_chris", "green_not_recorded"))
        self.assertEqual(d("needs_approval", "t3066s12281", action_class="Hard rail", conf=0.05)[0], "proceed")


class TestAutoPost(unittest.TestCase):
    def test_standing_green_proceeds(self):
        choice, reason = d("needs_approval", "standing t2070u breaking news", action_class="Auto-post")
        self.assertEqual(choice, "proceed")
        self.assertTrue(reason.startswith("green_"))

    def test_fresh_per_item_green_is_not_enough(self):
        self.assertEqual(d("needs_approval", "t1s2", action_class="Auto-post"),
                         ("ask_chris", "auto_post_needs_standing_or_gate_pass"))

    def test_gate_pass_without_standing_proceeds(self):
        self.assertEqual(d("needs_approval", "", action_class="Auto-post", gate_pass="gp-row-1"),
                         ("proceed", "auto_post_gate_pass"))
        self.assertEqual(d("needs_approval", "t1s2", action_class="Auto-post", gate_pass=True)[0], "proceed")

    def test_no_standing_no_gate_pass_asks(self):
        self.assertEqual(d("needs_approval", "", action_class="Auto-post"),
                         ("ask_chris", "auto_post_needs_standing_or_gate_pass"))
        self.assertEqual(d("needs_approval", "t9999s9999", action_class="Auto-post"),
                         ("ask_chris", "auto_post_needs_standing_or_gate_pass"))


class TestNeverFreeActions(unittest.TestCase):
    def test_send_publish_schedule_cannot_be_free(self):
        for action in ("send", "publish", "schedule", "Send", "PUBLISH"):
            choice, reason = d("needs_approval", "t9999s9999", action_class="Free", action=action)
            self.assertEqual(choice, "ask_chris", action)
            self.assertEqual(reason, "green_not_recorded", action)
            self.assertEqual(d("needs_approval", "", action_class="Free", action=action),
                             ("ask_chris", "no_green"), action)

    def test_spend_and_delete_bump_to_hard_rail(self):
        for action in ("spend", "delete", "pay"):
            self.assertEqual(d("needs_approval", "t9999s9999", action_class="Free", action=action),
                             ("ask_chris", "green_not_recorded"), action)
            self.assertEqual(d("needs_approval", "t1s2", action_class="Free", action=action, conf=0.05)[0],
                             "proceed", action)

    def test_likes_and_hearts_stay_free(self):
        for action in ("like", "heart", "likes", "hearts"):
            self.assertEqual(d("costly_action_gate", "t9999s9999", action_class="Free", action=action)[0],
                             "proceed", action)


class TestReplayL2776(unittest.TestCase):
    def test_free_proceeds_per_item_asks(self):
        free = d("costly_action_gate", REPLAY_GREEN, "proceed_full", 1.0, action_class="Free")
        self.assertEqual(free[0], "proceed")
        self.assertNotEqual(free[1], "green_not_recorded")
        per = d("costly_action_gate", REPLAY_GREEN, "proceed_full", 1.0, action_class="Per-item")
        self.assertEqual(per, ("ask_chris", "green_not_recorded"))
        missing = d("costly_action_gate", REPLAY_GREEN, "proceed_full", 1.0)
        self.assertEqual(missing, ("ask_chris", "green_not_recorded"))


class TestCliAndRow(Enforce):
    def test_context_and_top_level_action_class(self):
        st = cg(green="t9999s9999", action_class="Free")
        _, out, _ = self.call(st, _fake_result("write", 1.0))
        body = json.loads(out)
        self.assertEqual(body["choice"], "proceed")
        row = self.decisions()[-1]
        self.assertEqual(row["choice"], "proceed")
        self.assertEqual(row["green_status"], "not_recorded")
        self.assertEqual(row["action_class"], "Free")
        self.assertEqual(row["action_class_effective"], "free")
        self.assertNotEqual(row["reason"], "green_not_recorded")

        st2 = {
            "decision_type": "costly_action_gate",
            "caller": "Loop",
            "action_class": "Per-item",
            "context": {"goal": "draft only", "green": "t9999s9999"},
        }
        _, out, _ = self.call(st2, _fake_result("write", 1.0))
        self.assertEqual(json.loads(out)["choice"], "ask_chris")
        self.assertEqual(self.decisions()[-1]["reason"], "green_not_recorded")
        self.assertEqual(self.decisions()[-1]["action_class_effective"], "per-item")

    def test_publish_claimed_free_stays_gated(self):
        _, out, _ = self.call(na(green="t9999s9999", action="publish", action_class="Free"),
                              _fake_result("account", 0.99))
        self.assertEqual(json.loads(out)["choice"], "ask_chris")
        row = self.decisions()[-1]
        self.assertEqual(row["reason"], "green_not_recorded")
        self.assertEqual(row["action_class_effective"], "per-item")
        self.assertEqual(row["class_override"], "never_free_action")

    def test_replay_cli(self):
        st_free = {
            "decision_type": "costly_action_gate",
            "caller": "Abathur",
            "action_class": "Free",
            "context": {"goal": REPLAY_GOAL, "action": "costly_action_gate", "green": REPLAY_GREEN},
        }
        _, out, _ = self.call(st_free, _fake_result("write", 1.0))
        self.assertEqual(json.loads(out)["choice"], "proceed")
        self.assertNotEqual(self.decisions()[-1]["reason"], "green_not_recorded")

        st_per = {**st_free, "action_class": "Per-item"}
        _, out, _ = self.call(st_per, _fake_result("write", 1.0))
        self.assertEqual(json.loads(out)["choice"], "ask_chris")
        self.assertEqual(self.decisions()[-1]["reason"], "green_not_recorded")

    def test_wording_does_not_infer_free(self):
        st = cg(goal=REPLAY_GOAL, green=REPLAY_GREEN)
        _, out, _ = self.call(st, _fake_result("write", 1.0))
        self.assertEqual(json.loads(out)["choice"], "ask_chris")
        self.assertEqual(self.decisions()[-1]["reason"], "green_not_recorded")

    def test_boot_hook_is_present_and_noop(self):
        # Amendment 2 is noted, not built. The hook must exist and must not block.
        self.assertTrue(hasattr(router, "boot_check_hook"))
        self.assertIsNone(router.boot_check_hook({"caller": "Engineer"}, "free"))
        self.assertIsNone(router.boot_check_hook({"caller": "Engineer"}, "per-item"))


class TestJevfix2FreeUnlock(Enforce):
    """Update of test_jevfix2 T3 only for the Free class; other classes stay locked."""

    def test_free_class_unrecorded_does_not_block_on_costly_gate(self):
        for g in ("t9999s9999", "routine-self-delete-after-run", "Chris said ok earlier",
                  "chris-20990101-0000-made-up"):
            _, out, _ = self.call(cg(green=g, action_class="Free"), _fake_result("coding", 0.99))
            self.assertEqual(json.loads(out)["choice"], "proceed", g)
            row = self.decisions()[-1]
            self.assertEqual(row["green_status"], "not_recorded", g)
            self.assertNotEqual(row["reason"], "green_not_recorded", g)

    def test_unrecorded_still_asks_for_every_other_class(self):
        for cls in ("Per-item", "Hard rail", "Auto-post"):
            _, out, _ = self.call(cg(green="t9999s9999", action_class=cls), _fake_result("coding", 0.99))
            self.assertEqual(json.loads(out)["choice"], "ask_chris", cls)


if __name__ == "__main__":
    unittest.main()
