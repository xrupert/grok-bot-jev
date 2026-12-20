"""ENG-177 hardening tests (Vet VET-eng177: F1, F2, F4, F5, F7). Staged only. Mocked API; no paid calls."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from src import router
from tests.test_budget_check_20261211 import BudgetBase, EXEMPT
from tests.test_jevfix2_20261116 import cg, na


class TestF1Exemptions(BudgetBase):
    def test_karen_name_not_on_server_list_not_exempt(self):
        self.cfg["budget_check"]["per_bot_cap_pct"] = {"Karen": 1}
        self.snap(bots=(("Karen", 40),))
        (self.profiles / "id0" / "profile.json").write_text(json.dumps({"name": "Someone Else"}))
        s = cg(green="t1s2"); s["caller"] = "Karen"
        self.go(s)
        row = self.last()
        self.assertTrue(row["budget_would_hold"])
        self.assertEqual(row["budget_caller_list"], "not_listed")

    def test_profiles_unreadable_grants_no_caller_exemption(self):
        self.cfg["budget_check"]["profiles_dir"] = str(Path(self.tmp.name) / "nope")
        self.cfg["budget_check"]["per_bot_cap_pct"] = {"Karen": 1}
        self.snap(bots=(("Karen", 40),))
        s = cg(green="t1s2"); s["caller"] = "Karen"
        self.go(s)
        self.assertTrue(self.last()["budget_would_hold"])
        self.assertEqual(self.last()["budget_caller_list"], "unavailable")

    def test_real_karen_still_exempt(self):
        self.cfg["budget_check"]["per_bot_cap_pct"] = {"Karen": 1}
        self.snap(bots=(("Karen", 40),))
        s = cg(green="t1s2"); s["caller"] = "Karen"
        self.go(s)
        self.assertEqual(self.last()["budget_exempt"], "caller:Karen")


class TestF2TaskKey(BudgetBase):
    def test_changing_side_fields_does_not_reset_count(self):
        for i, extra in enumerate(({}, {"notes": "a"}, {"notes": "b", "same_error_count": 0})):
            self.go(cg(goal="Render the Towns card", green="t1s2", **extra))
        row = self.last()
        self.assertTrue(row["budget_would_hold"])
        self.assertEqual(row["budget_repeat_prior"], 2)
        self.assertIn("budget_task_key", row)

    def test_goal_case_and_spacing_do_not_reset_count(self):
        for g in ("render the towns card", "Render  the Towns card", " RENDER THE TOWNS CARD "):
            self.go(cg(goal=g, green="t1s2"))
        self.assertTrue(self.last()["budget_would_hold"])

    def test_different_goal_is_a_different_task(self):
        for _ in range(3):
            self.go(cg(goal="task one", green="t1s2"))
        self.go(cg(goal="task two", green="t1s2"))
        self.assertFalse(self.last()["budget_would_hold"])

    def test_different_action_is_a_different_task(self):
        for _ in range(3):
            self.go(cg(goal="same goal", green="t1s2", action="render"))
        self.go(cg(goal="same goal", green="t1s2", action="publish_draft"))
        self.assertFalse(self.last()["budget_would_hold"])


def qc(caller="Loop", text="review text one", item="ep1", **ctx):
    return {"decision_type": "creative_qc", "caller": caller, "context": {"text": text, "item_id": item, **ctx}}


class TestF4Mutants(BudgetBase):
    def run_qc(self, state):
        with mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            self.run_cli(state)

    def test_qc_gate_off_row_still_carries_budget_fields(self):
        # kills: creative_qc hook moved after the gate-off return
        self.cfg["enabled"] = False
        self.snap()
        self.run_qc(qc())
        row = self.last()
        self.assertEqual(row["reason"], "gate_off")
        self.assertEqual(row["budget_mode"], "log_only")
        self.assertTrue(row["budget_would_hold"])

    def test_qc_bypass_marker_row_still_carries_budget_fields(self):
        self.snap()
        self.run_qc(qc(goal="no jev"))
        row = self.last()
        self.assertEqual(row["budget_mode"], "log_only")
        self.assertTrue(row["budget_would_hold"])

    def test_counter_filters_caller_even_when_task_key_matches(self):
        # kills: caller filter removed from the counter. Plant prior rows that carry Loop's task key under another caller.
        self.run_qc(qc(caller="Loop"))
        row = self.last()
        p = Path(self.tmp.name) / "decisions.jsonl"
        planted = dict(row, caller="Tuber")
        with open(p, "a") as f:
            for _ in range(3):
                f.write(json.dumps(planted) + chr(10))
        self.run_qc(qc(caller="Loop"))
        self.assertEqual(self.last()["budget_repeat_prior"], 1)
        self.assertFalse(self.last()["budget_would_hold"])

    def test_qc_repeat_counts_only_same_caller(self):
        # kills: caller filter removed from the repeat counter (QC input_hash is text only)
        for _ in range(3):
            self.run_qc(qc(caller="Loop"))
        self.assertTrue(self.last()["budget_would_hold"])
        self.run_qc(qc(caller="Tuber"))
        self.assertFalse(self.last()["budget_would_hold"])
        self.assertEqual(self.last()["budget_repeat_prior"], 0)


class TestF5Scan(BudgetBase):
    def test_scan_reads_only_the_tail(self):
        s = cg(goal="tail test", green="t1s2")
        self.go(s)
        row = self.last()
        p = Path(self.tmp.name) / "decisions.jsonl"
        old_rows = [json.dumps(row) for _ in range(3)]
        filler = [json.dumps({"caller": "x", "pad": "y" * 200}) for _ in range(50)]
        p.write_text("\n".join(old_rows + filler) + "\n")
        self.cfg["budget_check"]["scan_tail_bytes"] = 4000
        self.go(s)
        self.assertFalse(self.last()["budget_would_hold"])   # old repeats are outside the tail window
        self.cfg["budget_check"]["scan_tail_bytes"] = 10_000_000
        p.write_text("\n".join(old_rows + filler) + "\n")
        self.go(s)
        self.assertTrue(self.last()["budget_would_hold"])

    def test_scan_refuses_symlinked_log(self):
        # N6 (d): the symlink target holds 3 matching prior rows; a reader that follows the link would count 3.
        s = cg(goal="symlink scan", green="t1s2")
        self.go(s)
        row = self.last()
        real = Path(self.tmp.name) / "real.jsonl"
        real.write_text("".join(json.dumps(row) + chr(10) for _ in range(3)))
        link = Path(self.tmp.name) / "dec-link.jsonl"
        os.symlink(real, link)
        key = row["budget_task_key"]
        self.assertEqual(router._budget_repeat_prior_task(key, {"caller": "Loop"}, real, {}), (3, None))   # control: real file counts
        # r2 Vet M3: a symlinked log is still refused, and now says so
        self.assertEqual(router._budget_repeat_prior_task(key, {"caller": "Loop"}, link, {}), (0, "symlink"))



class TestF7PerLeverModes(BudgetBase):
    def test_defaults_all_log_only(self):
        self.go(cg(green="t1s2"))
        self.assertEqual(self.last()["budget_lever_modes"], {"bot_cap": "log_only", "fleet_ceiling": "log_only", "repeat": "log_only"})

    def test_one_lever_off_leaves_others(self):
        self.cfg["budget_check"]["levers"] = {"bot_cap": "off"}
        self.snap()
        self.go(cg(goal="lever a", green="t1s2"))
        self.assertFalse(self.last()["budget_would_hold"])
        self.cfg["budget_check"]["fleet_ceiling_pct"] = 50
        self.go(cg(goal="lever b", green="t1s2"))
        self.assertEqual(self.last()["budget_reasons"], ["fleet_ceiling"])

    def test_repeat_lever_off(self):
        self.cfg["budget_check"]["levers"] = {"repeat": {"mode": "off"}}
        s = cg(goal="rep off", green="t1s2")
        for _ in range(4):
            self.go(s)
        self.assertFalse(self.last()["budget_would_hold"])

    def test_enforce_on_a_lever_is_log_only_and_recorded(self):
        self.cfg["budget_check"]["levers"] = {"repeat": "enforce"}
        self.snap()
        body = self.go(cg(green="t1s2"))
        row = self.last()
        self.assertEqual(row["budget_lever_modes"]["repeat"], "log_only")
        self.assertEqual(row["budget_mode_requested"]["repeat"], "enforce")
        self.assertEqual(body["choice"], "proceed")

    def test_master_off_turns_all_off(self):
        self.cfg["budget_check"]["mode"] = "off"
        self.go(cg(green="t1s2"))
        self.assertNotIn("budget_mode", self.last())


class TestN6Gaps(BudgetBase):
    def test_approved_post_needs_to_be_on_the_config_list(self):
        # N6 (b): a recorded green plus action publish is not exempt when class:approved_post is not in the one list
        self.snap()
        self.cfg["budget_check"]["exemptions"] = [e for e in EXEMPT if e != "class:approved_post"]
        self.go(na(green="t3066s12281", action="publish"))
        row = self.last()
        self.assertTrue(row["budget_would_hold"])
        self.assertNotIn("budget_exempt", row)

    def test_approved_post_exempt_when_listed(self):
        self.snap()
        self.go(na(green="t3066s12281", action="publish"))
        self.assertEqual(self.last()["budget_exempt"], "class:approved_post")
