"""t4341s18248 round 2: regression tests for Vet findings H1/L3, M1, M2, M3, M4, L1, L2, L4.
Staged only. Mocked API; no paid calls."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest import mock

import yaml

from src import config, greens, router
from tests.test_budget_check_20261211 import BudgetBase
from tests.test_cli_harness import _fake_result
from tests.test_jevfix2_20261116 import cg, na
from tests.test_budget_hardening_eng177 import qc

NAN, INF = float("nan"), float("inf")


class R2Base(BudgetBase):
    def setUp(self):
        super().setUp()
        self.cfg["budget_check"].update(mode="enforce", fleet_ceiling_pct=75, per_bot_cap_pct={"Loop": 12},
                                       levers={"repeat": "enforce", "fleet_ceiling": "log_only",
                                               "bot_cap": "log_only"})
        self.snap(limit=10.0, bots=(("Loop", 1),))
        self.dec = Path(self.cfg["logging"]["decisions_path"])

    def levers(self, **kw):
        self.cfg["budget_check"]["levers"] = {"repeat": "log_only", "fleet_ceiling": "log_only",
                                             "bot_cap": "log_only", **kw}

    def repeat(self, n, goal="r2 repeat"):
        body = None
        for _ in range(n):
            body = self.go(cg(goal=goal, green="t1s2"))
        return body

    def timed_cli(self, state, limit=5.0):
        t0 = time.monotonic()
        with mock.patch.object(router, "system_one", return_value=_fake_result("coding", 0.9)):
            rc, out, _ = self.run_cli(state)
        self.assertLess(time.monotonic() - t0, limit, "call took too long (possible FIFO hang)")
        return json.loads(out)

    def assertHeld(self, body, reason):
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], reason)


class TestH1L3ConfigShipsLogOnly(R2Base):
    def test_both_configs_log_only_all_levers_log_only(self):
        for path in (config.CONFIG_PATH, config.EXAMPLE_PATH):
            bc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))["budget_check"]
            # t4347s18279 (Stage 1 live): master enforce + repeat enforce (3x/24h); fleet_ceiling and bot_cap stay log_only
            self.assertEqual(bc["mode"], "enforce", str(path))
            self.assertEqual(bc["levers"], {"bot_cap": "log_only", "fleet_ceiling": "log_only", "repeat": "enforce"})
            self.assertEqual(bc["fleet_ceiling_pct"], 75)
            self.assertEqual(bc["repeat_would_hold_at"], 3)
            self.assertEqual(bc["repeat_window_hours"], 24)
            self.assertEqual(bc["per_bot_cap_pct"]["default"], 8)
        boot = yaml.safe_load(Path(config.CONFIG_PATH).read_text(encoding="utf-8"))["boot_check"]
        self.assertEqual(boot["mode"], "log_only")


class TestM1InvalidModes(R2Base):
    def test_invalid_master_values_fail_closed(self):
        for mode in ("enfroce", "ENFORCE", True, 1, None, ["enforce"], ""):
            self.cfg["budget_check"]["mode"] = mode
            self.assertHeld(self.go(cg(green="t1s2")), "budget_config_invalid")

    def test_missing_master_fails_closed(self):
        self.cfg["budget_check"].pop("mode")
        self.assertHeld(self.go(cg(green="t1s2")), "budget_config_invalid")

    def test_invalid_lever_values_fail_closed(self):
        for bad in ("enfroce", True, 1, None, "Enforce"):
            self.levers(repeat=bad)
            self.assertHeld(self.go(cg(green="t1s2")), "budget_config_invalid")

    def test_levers_not_dict_fails_closed(self):
        self.cfg["budget_check"]["levers"] = ["repeat"]
        self.assertHeld(self.go(cg(green="t1s2")), "budget_config_invalid")

    def test_budget_check_not_dict_fails_closed(self):
        self.cfg["budget_check"] = "enforce"
        self.assertHeld(self.go(cg(green="t1s2")), "budget_config_invalid")

    def test_invalid_config_creative_qc_is_human(self):
        self.cfg["budget_check"]["mode"] = "enfroce"
        rc, out, _ = self.run_cli(qc())
        self.assertEqual(json.loads(out)["decision"], "human")

    def test_valid_modes_still_work(self):
        self.cfg["budget_check"]["mode"] = "off"
        self.assertEqual(self.repeat(4)["choice"], "proceed")
        self.cfg["budget_check"]["mode"] = False   # YAML bare off
        self.assertEqual(self.repeat(4, "bare off")["choice"], "proceed")

    def test_absent_block_stays_log_only(self):
        self.cfg.pop("budget_check")
        self.assertEqual(self.go(cg(green="t1s2"))["choice"], "proceed")


class TestM2InvalidThresholds(R2Base):
    def check(self, key, values):
        for v in values:
            self.cfg["budget_check"][key] = v
            self.assertHeld(self.go(cg(green="t1s2")), "budget_config_invalid")
        self.cfg["budget_check"][key] = {"repeat_would_hold_at": 3, "repeat_window_hours": 24,
                                        "fleet_ceiling_pct": 75}.get(key, {})

    def test_repeat_would_hold_at(self):
        self.check("repeat_would_hold_at", [NAN, INF, 1e30, -1, 0, True, "3", 3.0, 1001, None])

    def test_repeat_window_hours(self):
        self.check("repeat_window_hours", [NAN, INF, 1e12, -1, 0, True, "24", 169])

    def test_fleet_ceiling_pct(self):
        self.check("fleet_ceiling_pct", [NAN, INF, -1, 0, True, "75", 101])

    def test_per_bot_cap_values(self):
        for caps in ({"Loop": NAN}, {"Loop": INF}, {"Loop": -1}, {"Loop": 0}, {"Loop": True}, {"Loop": "12"},
                     {"Loop": 101}, "nonsense", [12]):
            self.cfg["budget_check"]["per_bot_cap_pct"] = caps
            self.assertHeld(self.go(cg(green="t1s2")), "budget_config_invalid")

    def test_internal_error_holds_when_enforcing(self):
        with mock.patch.object(router, "_budget_eval2", side_effect=RuntimeError("boom")):
            self.assertHeld(self.go(cg(green="t1s2")), "budget_internal_error")

    def test_internal_error_log_only_does_not_hold(self):
        self.cfg["budget_check"]["mode"] = "log_only"
        with mock.patch.object(router, "_budget_eval2", side_effect=RuntimeError("boom")):
            self.assertEqual(self.go(cg(green="t1s2"))["choice"], "proceed")


class TestM3DecisionsLog(R2Base):
    def swap(self, kind):
        real = Path(self.tmp.name) / "real-decisions.jsonl"
        if self.dec.exists() or self.dec.is_symlink():
            os.replace(self.dec, real) if not self.dec.is_dir() else None
        if kind == "symlink":
            os.symlink(real, self.dec)
        elif kind == "dangling":
            os.symlink(Path(self.tmp.name) / "nowhere.jsonl", self.dec)
        elif kind == "fifo":
            os.mkfifo(self.dec)
        elif kind == "dir":
            self.dec.mkdir()

    def test_symlink_fails_closed(self):
        self.repeat(2)
        self.swap("symlink")
        self.assertHeld(self.timed_cli(cg(goal="r2 repeat", green="t1s2")), "budget_decisions_log_invalid")

    def test_dangling_symlink_fails_closed(self):
        self.swap("dangling")
        self.assertHeld(self.timed_cli(cg(green="t1s2")), "budget_decisions_log_invalid")

    def test_fifo_fails_closed_without_hanging(self):
        self.swap("fifo")
        self.assertHeld(self.timed_cli(cg(green="t1s2")), "budget_decisions_log_invalid")

    def test_directory_fails_closed(self):
        self.swap("dir")
        self.assertHeld(self.timed_cli(cg(green="t1s2")), "budget_decisions_log_invalid")

    def test_too_large_fails_closed(self):
        with mock.patch.object(router, "BUDGET_DECISIONS_MAX_BYTES", 1):
            self.dec.write_text("{}\n{}\n")
            self.assertHeld(self.go(cg(green="t1s2")), "budget_decisions_log_invalid")

    def test_missing_non_symlink_counts_zero(self):
        self.dec.unlink()
        # Budget counts 0 prior rows for a missing non-symlink log. The existing stop-retry history check
        # still fails closed on a missing decisions.jsonl (stop_retry_history_missing), which is unchanged.
        self.assertEqual(router._budget_repeat_prior_task("x", {"caller": "Loop"}, self.dec, {}), (0, None))
        body = self.go(cg(green="t1s2"))
        self.assertNotEqual(body.get("gate_reason"), "budget_decisions_log_invalid")
        self.assertEqual(body.get("gate_reason"), "stop_retry_history_missing")

    def test_symlink_log_only_does_not_hold(self):
        # r3 (Vet R2-M1): a symlinked decisions log now fails closed in log_only too
        self.cfg["budget_check"]["mode"] = "log_only"
        self.swap("symlink")
        body = self.timed_cli(cg(green="t1s2"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "decisions_log_invalid")
        # the logger refuses to append through a symlink, so check the scan directly
        self.assertEqual(router._budget_repeat_prior_task("x", {"caller": "Loop"}, self.dec, {}), (0, "symlink"))
        self.assertEqual((Path(self.tmp.name) / "real-decisions.jsonl").read_text(), "")

    def test_logger_refuses_symlink_and_fifo(self):
        from src.logger import log_run
        target = Path(self.tmp.name) / "target.jsonl"
        target.write_text("")
        link = Path(self.tmp.name) / "link.jsonl"
        os.symlink(target, link)
        log_run(link, {"a": 1})
        self.assertEqual(target.read_text(), "")
        fifo = Path(self.tmp.name) / "fifo.jsonl"
        os.mkfifo(fifo)
        t0 = time.monotonic()
        log_run(fifo, {"a": 1})
        self.assertLess(time.monotonic() - t0, 2.0)
        ok = Path(self.tmp.name) / "ok.jsonl"
        log_run(ok, {"a": 1})
        self.assertEqual(json.loads(ok.read_text())["a"], 1)


class TestL1UsageState(R2Base):
    def setUp(self):
        super().setUp()
        self.levers(fleet_ceiling="enforce", bot_cap="enforce")

    def swap_state(self, kind):
        real = Path(self.tmp.name) / "real-state.json"
        os.replace(self.state_path, real)
        if kind == "symlink":
            os.symlink(real, self.state_path)
        elif kind == "fifo":
            os.mkfifo(self.state_path)
        elif kind == "dir":
            self.state_path.mkdir()

    def held_state(self):
        body = self.timed_cli(cg(green="t1s2"))
        self.assertHeld(body, "budget_usage_state_invalid")

    def test_symlink(self):
        self.swap_state("symlink"); self.held_state()

    def test_fifo(self):
        self.swap_state("fifo"); self.held_state()

    def test_dir(self):
        self.swap_state("dir"); self.held_state()

    def test_missing(self):
        self.state_path.unlink(); self.held_state()

    def test_corrupt(self):
        self.state_path.write_text("nope"); self.held_state()

    def test_stale(self):
        self.snap(age_h=40, limit=10.0); self.held_state()

    def test_ok_snapshot_still_enforces_normally(self):
        self.snap(limit=80.0, bots=(("Loop", 1),))
        self.assertHeld(self.go(cg(green="t1s2")), "budget_hold_fleet_ceiling")
        self.snap(limit=10.0, bots=(("Loop", 1),))
        self.assertEqual(self.go(cg(goal="ok2", green="t1s2"))["choice"], "proceed")

    def test_stage1_repeat_only_ignores_bad_snapshot(self):
        self.levers(repeat="enforce")
        self.state_path.unlink()
        self.assertEqual(self.go(cg(green="t1s2"))["choice"], "proceed")

    def test_log_only_logs_without_blocking(self):
        self.cfg["budget_check"]["mode"] = "log_only"
        self.swap_state("fifo")
        self.assertEqual(self.timed_cli(cg(green="t1s2"))["choice"], "proceed")
        self.assertEqual(self.last()["budget_snapshot"], "not_regular")


class TestM4Revoked(BudgetBase):
    def reg(self, kind):
        return greens.Registry([
            {"id": "t1s2", "kind": "green"}, {"id": "t2070u", "kind": "standing"},
            {"id": "t1s2", "kind": kind}, {"id": "t2070u", "kind": kind}])

    def test_revoke_and_revoked_both_revoke(self):
        for kind in ("revoke", "revoked"):
            r = self.reg(kind)
            self.assertEqual(r.check("t1s2")[0], "not_recorded", kind)
            self.assertEqual(r.check("t2070u")[0], "not_recorded", kind)

    def test_revoked_green_does_not_proceed_needs_approval(self):
        reg = self.reg("revoked")
        self.assertEqual(router.decide_ex("needs_approval", "t1s2", "proceed_full", 0.9, 0.70, 0.5, reg)[0],
                         "ask_chris")


class TestL2Confidence(BudgetBase):
    def test_non_finite_confidence_with_green_never_proceeds(self):
        for g in ("t1s2", "t2070u"):
            for c in (NAN, INF, -INF, "abc"):
                got = router.decide_ex("costly_action_gate", g, "proceed_full", c, 0.70, 0.5)
                self.assertEqual(got, ("ask_chris", "invalid_confidence"), (g, c))

    def test_non_finite_confidence_without_green(self):
        self.assertEqual(router.decide_ex("costly_action_gate", "", "proceed_full", NAN, 0.70, 0.5)[0], "ask_chris")

    def test_needs_approval_green_unchanged(self):
        self.assertEqual(router.decide_ex("needs_approval", "t1s2", "proceed_full", NAN, 0.70, 0.5)[0], "proceed")

    def test_finite_bands_unchanged(self):
        d = router.decide_ex
        self.assertEqual(d("costly_action_gate", "t1s2", "proceed_full", 0.6, 0.70, 0.5)[0], "cheaper_lane")
        self.assertEqual(d("costly_action_gate", "t1s2", "proceed_full", 0.8, 0.70, 0.5)[0], "proceed")
