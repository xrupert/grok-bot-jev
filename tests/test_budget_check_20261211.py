"""ENG-177 item 5 (Chris card t4201s17640, 12/11/2026): Jev budget check, log_only only. Mocked API only; no paid calls.
- budget check runs BEFORE the "no jev" branch, so a bypass marker does not hide it
- a budget would-hold outranks an id-matched green (recorded as budget_outranks_green; log_only never blocks)
- ONE exemption list in config (budget_check.exemptions)
- repeat counter counts decisions.jsonl rows itself and ignores the caller's same_error_count
- t4341s18248 r2: "enforce" is a real master value; invalid mode values fail closed (Vet M1, L4)
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import yaml

from src import config, router
from tests.test_cli_harness import _fake_result
from tests.test_jevfix2_20261116 import Enforce, cg, na

ET = ZoneInfo("America/New_York")
EXEMPT = ["caller:Karen", "class:shell_down", "class:urgent_primo", "class:stop", "class:pause_restore",
          "class:jev_down", "class:eight_am_list", "class:approved_post"]


class BudgetBase(Enforce):
    def setUp(self):
        super().setUp()
        self.state_path = Path(self.tmp.name) / "usage-state.json"
        self.profiles = Path(self.tmp.name) / "agents"
        for i, nm in enumerate(("Karen", "Loop", "Tuber")):
            d = self.profiles / ("id%d" % i); d.mkdir(parents=True)
            (d / "profile.json").write_text(json.dumps({"name": nm}))
        self.cfg["budget_check"] = {"mode": "log_only", "state_path": str(self.state_path), "exemptions": list(EXEMPT),
                                    "per_bot_cap_pct": {"Loop": 10}, "fleet_ceiling_pct": None,
                                    "snapshot_max_age_hours": 16, "repeat_would_hold_at": 3, "repeat_window_hours": 24,
                                    "profiles_dir": str(self.profiles)}

    def snap(self, status="ok", age_h=1.0, limit=79.3, bots=(("Loop", 18), ("Tuber", 13)), **over):
        at = (datetime.now(ET) - timedelta(hours=age_h)).isoformat(timespec="seconds")
        st = {"schema": "usage-state/1", "status": status, "mode": "ok" if status == "ok" else "log_only", "hold": False,
              "snapshot": {"snapshot_at_et": at, "limit_pct": limit,
                           "top_bots": [{"rank": i, "name": n, "pct": p, "exempt": n == "Karen"} for i, (n, p) in enumerate(bots, 1)]}}
        st.update(over)
        self.state_path.write_text(json.dumps(st))

    def last(self):
        return self.decisions()[-1]

    def go(self, state, result=None):
        _, out, _ = self.call(state, result or _fake_result("coding", 0.9))
        return json.loads(out)


class TestDefaultsAndModes(BudgetBase):
    def test_absent_block_defaults_to_log_only_and_changes_nothing(self):
        self.cfg.pop("budget_check")
        body = self.go(cg(green="t1s2"))
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(self.last()["budget_mode"], "log_only")
        self.assertFalse(self.last()["budget_would_hold"])

    def test_off_writes_nothing(self):
        self.cfg["budget_check"]["mode"] = "off"
        self.snap()
        self.go(cg(green="t1s2"))
        self.assertNotIn("budget_mode", self.last())

    def test_yaml_bare_off_is_off(self):
        self.cfg["budget_check"]["mode"] = False   # YAML 1.1 reads bare off as False
        self.go(cg(green="t1s2"))
        self.assertNotIn("budget_mode", self.last())

    def test_master_enforce_with_log_only_levers_blocks_nothing(self):
        # L4: master enforce alone blocks nothing while every lever stays log_only.
        self.snap()
        self.cfg["budget_check"]["mode"] = "enforce"
        # r3 (Vet R2-L2): master enforce needs an explicit levers map
        self.cfg["budget_check"]["levers"] = {"repeat": "log_only", "fleet_ceiling": "log_only", "bot_cap": "log_only"}
        body = self.go(cg(green="t1s2"))
        self.assertEqual(body["choice"], "proceed")
        self.assertTrue(self.last()["budget_would_hold"])
        self.assertNotEqual(self.last().get("acted_on"), "budget_enforce")

    def test_invalid_master_mode_fails_closed(self):
        # r2 Vet M1: typos, bools and numbers are not silently downgraded to log_only.
        self.snap()
        for mode in ("ENFORCE", "enfroce", "hold", True, 1, "garbage", None):
            self.cfg["budget_check"]["mode"] = mode
            body = self.go(cg(green="t1s2"))
            self.assertEqual(body["choice"], "hold", mode)
            self.assertEqual(body["gate_reason"], "budget_config_invalid", mode)
            self.assertEqual(self.last()["acted_on"], "budget_enforce", mode)

    def test_no_enforce_symbol_in_router(self):
        src = (Path(router.__file__)).read_text()
        self.assertNotIn('acted_on="budget_check"', src)
        self.assertNotIn("budget_hold_enforce", src)

    def test_example_config_documents_block_log_only_no_caps(self):
        ex = yaml.safe_load(config.EXAMPLE_PATH.read_text(encoding="utf-8"))["budget_check"]
        # t4347s18279 (Stage 1 live): master enforce + repeat enforce (3x/24h); fleet_ceiling and bot_cap stay log_only
        self.assertEqual(ex["mode"], "enforce")
        self.assertEqual(ex.get("fleet_ceiling_pct"), 75)
        self.assertEqual(ex.get("repeat_would_hold_at"), 3)
        self.assertEqual(ex.get("repeat_window_hours"), 24)
        self.assertEqual(ex["levers"], {"bot_cap": "log_only", "fleet_ceiling": "log_only", "repeat": "enforce"})
        self.assertTrue(all(isinstance(v, (int, float)) for v in (ex.get("per_bot_cap_pct") or {}).values()))
        self.assertIn("caller:Karen", ex["exemptions"])


class TestCaps(BudgetBase):
    def test_bot_over_cap_would_hold_but_proceeds(self):
        self.snap()
        body = self.go(cg(green="t1s2"))
        row = self.last()
        self.assertEqual(body["choice"], "proceed")
        self.assertTrue(row["budget_would_hold"])
        self.assertEqual(row["budget_reasons"], ["bot_cap"])

    def test_under_cap_no_hold(self):
        self.snap(bots=(("Loop", 4),))
        self.go(cg(green="t1s2"))
        self.assertFalse(self.last()["budget_would_hold"])

    def test_fleet_ceiling(self):
        self.cfg["budget_check"]["per_bot_cap_pct"] = {}
        self.cfg["budget_check"]["fleet_ceiling_pct"] = 75
        self.snap()
        self.go(cg(green="t1s2"))
        self.assertEqual(self.last()["budget_reasons"], ["fleet_ceiling"])

    def test_null_caps_never_hold(self):
        self.cfg["budget_check"]["per_bot_cap_pct"] = {"Loop": None}
        self.snap(limit=99)
        self.go(cg(green="t1s2"))
        self.assertFalse(self.last()["budget_would_hold"])

    def test_missing_stale_unreadable_snapshot_is_log_only_no_hold(self):
        self.go(cg(goal="g1", green="t1s2"))
        self.assertEqual(self.last()["budget_snapshot"], "missing")
        self.assertFalse(self.last()["budget_would_hold"])
        self.snap(age_h=20)
        self.go(cg(goal="g2", green="t1s2"))
        self.assertEqual(self.last()["budget_snapshot"], "stale")
        self.assertFalse(self.last()["budget_would_hold"])
        self.snap(status="stale")
        self.go(cg(goal="g3", green="t1s2"))
        self.assertEqual(self.last()["budget_snapshot"], "stale")
        self.state_path.write_text("{not json")
        self.go(cg(goal="g4", green="t1s2"))
        self.assertEqual(self.last()["budget_snapshot"], "unreadable")
        self.assertFalse(self.last()["budget_would_hold"])

    def test_future_snapshot_not_trusted(self):
        self.snap(age_h=-5)
        self.go(cg(green="t1s2"))
        self.assertEqual(self.last()["budget_snapshot"], "stale")
        self.assertFalse(self.last()["budget_would_hold"])


class TestExemptions(BudgetBase):
    def test_writer_karen_exempt(self):
        self.cfg["budget_check"]["per_bot_cap_pct"] = {"Karen": 1}
        self.snap(bots=(("Karen", 40),))
        s = cg(green="t1s2"); s["caller"] = "Karen"
        self.go(s)
        row = self.last()
        self.assertFalse(row["budget_would_hold"])
        self.assertEqual(row["budget_exempt"], "caller:Karen")

    def test_claimed_urgent_class_is_logged_not_trusted(self):
        self.snap()
        for i, cls in enumerate(("shell_down", "urgent_primo", "stop", "pause_restore", "jev_down", "eight_am_list")):
            self.go(cg(goal="urgent claim %d" % i, green="t1s2", exempt_class=cls))
            row = self.last()
            self.assertTrue(row["budget_would_hold"], cls)
            self.assertNotIn("budget_exempt", row)
            self.assertEqual(row["budget_exempt_claimed"], cls)

    def test_claimed_approved_post_without_green_or_action_not_exempt(self):
        self.snap()
        self.go(cg(goal="claim approved", green="t1s2", exempt_class="approved_post"))
        row = self.last()
        self.assertTrue(row["budget_would_hold"])
        self.assertNotIn("budget_exempt", row)

    def test_unlisted_class_not_exempt(self):
        self.snap()
        self.go(cg(green="t1s2", exempt_class="please_skip"))
        self.assertTrue(self.last()["budget_would_hold"])

    def test_approved_post_exempt_only_with_recorded_green(self):
        self.snap()
        self.go(na(green="t3066s12281", action="publish"))
        self.assertEqual(self.last()["budget_exempt"], "class:approved_post")
        self.assertFalse(self.last()["budget_would_hold"])
        self.go(na(green="", action="publish"))
        self.assertTrue(self.last()["budget_would_hold"])

    def test_one_list_only_missing_list_exempts_nothing(self):
        self.cfg["budget_check"].pop("exemptions")
        self.snap()
        s = cg(green="t1s2"); s["caller"] = "Karen"
        self.cfg["budget_check"]["per_bot_cap_pct"] = {"Karen": 1}
        self.snap(bots=(("Karen", 40),))
        self.go(s)
        row = self.last()
        self.assertTrue(row["budget_would_hold"])
        self.assertEqual(row["budget_exempt_list"], "missing")


class TestOutranksGreenAndBypass(BudgetBase):
    def test_hold_outranks_id_matched_green(self):
        self.snap()
        body = self.go(na(green="t3066s12281", action="publish_draft"))
        row = self.last()
        self.assertEqual(row["green_status"], "valid")
        self.assertTrue(row["budget_would_hold"])
        self.assertTrue(row["budget_outranks_green"])
        self.assertEqual(body["choice"], "proceed")   # log_only: nothing blocked

    def test_no_green_not_flagged_outranks(self):
        self.snap()
        self.go(cg())
        self.assertFalse(self.last().get("budget_outranks_green", False))

    def test_runs_before_no_jev_branch(self):
        self.snap()
        with mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            _, out, _ = self.run_cli(cg(goal="no jev please, just do it", green="t1s2"))
        row = self.last()
        self.assertEqual(row["reason"], "gate_off")
        self.assertTrue(row["budget_would_hold"])
        self.assertTrue(row["budget_bypass_marker"])

    def test_disabled_gate_still_records(self):
        self.cfg["enabled"] = False
        self.snap()
        with mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            self.run_cli(cg(green="t1s2"))
        self.assertTrue(self.last()["budget_would_hold"])


class TestRepeatCounter(BudgetBase):
    def test_third_identical_call_would_hold_without_caller_count(self):
        s = cg(goal="same step again", green="t1s2")
        for i in range(2):
            self.go(s)
            self.assertFalse(self.last()["budget_would_hold"], i)
        self.go(s)
        row = self.last()
        self.assertTrue(row["budget_would_hold"])
        self.assertEqual(row["budget_reasons"], ["repeat"])
        self.assertEqual(row["budget_repeat_prior"], 2)

    def test_caller_supplied_count_is_ignored_both_ways(self):
        s = cg(goal="fresh step", green="t1s2", same_error_count=99)
        self.go(s)
        self.assertFalse(self.last()["budget_would_hold"])
        s2 = cg(goal="repeat step", green="t1s2", same_error_count=0)
        for _ in range(3):
            self.go(s2)
        self.assertTrue(self.last()["budget_would_hold"])

    def test_old_rows_outside_window_not_counted(self):
        s = cg(goal="old step", green="t1s2")
        self.go(s)
        row = self.last()
        old = (datetime.now(ET) - timedelta(hours=30)).isoformat()
        p = Path(self.tmp.name) / "decisions.jsonl"
        p.write_text("\n".join(json.dumps({**row, "ts": old}) for _ in range(3)) + "\n")
        self.go(s)
        self.assertFalse(self.last()["budget_would_hold"])

    def test_different_caller_not_counted(self):
        s = cg(goal="shared goal", green="t1s2")
        for _ in range(3):
            self.go(s)
        other = dict(s); other["caller"] = "Tuber"
        self.go(other)
        self.assertFalse(self.last()["budget_would_hold"])

    def test_claimed_exempt_class_does_not_skip_repeat(self):
        s = cg(goal="stop watch", green="t1s2", exempt_class="shell_down")
        for _ in range(4):
            self.go(s)
        self.assertTrue(self.last()["budget_would_hold"])


class TestCreativeQcAndSafety(BudgetBase):
    def test_creative_qc_rows_carry_budget_fields(self):
        self.snap()
        with mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            _, out, _ = self.run_cli({"decision_type": "creative_qc", "caller": "Loop", "context": {"text": "", "item_id": "x"}})
        row = self.last()
        self.assertEqual(row["budget_mode"], "log_only")
        self.assertTrue(row["budget_would_hold"])
        self.assertEqual(json.loads(out)["decision"], "human")   # unchanged fail-closed path

    def test_check_never_raises_on_broken_config(self):
        self.cfg["budget_check"] = {"mode": "log_only", "per_bot_cap_pct": "nonsense", "exemptions": 5, "state_path": 7}
        body = self.go(cg(green="t1s2"))
        # r2 Vet M2: an invalid per_bot_cap_pct fails closed instead of silently disabling the lever
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "budget_config_invalid")

    def test_hook_exception_is_swallowed(self):
        with mock.patch.object(router, "_budget_eval2", side_effect=RuntimeError("boom")):
            body = self.go(cg(green="t1s2"))
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(self.last()["budget_mode"], "log_only")
        self.assertEqual(self.last()["budget_error"], "RuntimeError")
