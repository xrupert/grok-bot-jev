"""t4341s18248 round 3: Vet R2-M1 (FIFO/symlink decisions log in log_only), R2-L1, R2-L2, R2-L5.
Staged only. Mocked API; no paid calls."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest import mock

from src import cost, greens, history, router
from tests.test_budget_check_20261211 import BudgetBase
from tests.test_cli_harness import _fake_result
from tests.test_jevfix2_20261116 import cg, na
from tests.test_budget_hardening_eng177 import qc


class R3Base(BudgetBase):
    def setUp(self):
        super().setUp()
        self.dec = Path(self.cfg["logging"]["decisions_path"])

    def swap(self, kind):
        real = Path(self.tmp.name) / "real-decisions.jsonl"
        os.replace(self.dec, real)
        if kind == "fifo":
            os.mkfifo(self.dec)
        elif kind == "symlink":
            os.symlink(real, self.dec)
        elif kind == "dangling":
            os.symlink(Path(self.tmp.name) / "nowhere", self.dec)
        elif kind == "dir":
            self.dec.mkdir()

    def timed(self, state):
        t0 = time.monotonic()
        with mock.patch.object(router, "system_one", return_value=_fake_result("coding", 0.9)):
            rc, out, _ = self.run_cli(state)
        dt = time.monotonic() - t0
        self.assertLess(dt, 1.0, f"took {dt:.2f}s")
        return json.loads(out)


class TestR2M1LogOnlyHostileLog(R3Base):
    def check(self, kind, state, want_choice):
        self.swap(kind)
        body = self.timed(state)
        self.assertEqual(body["choice"], want_choice, (kind, body))
        if "gate_reason" in body:
            self.assertEqual(body["gate_reason"], "decisions_log_invalid", (kind, body))

    def test_log_only_fifo_fails_closed_fast(self):
        self.check("fifo", cg(green="t1s2"), "hold")

    def test_log_only_symlink_fails_closed_fast(self):
        self.check("symlink", cg(green="t1s2"), "hold")

    def test_log_only_dangling_symlink_and_dir(self):
        self.check("dangling", cg(green="t1s2"), "hold")

    def test_log_only_dir(self):
        self.check("dir", cg(green="t1s2"), "hold")

    def test_log_only_fifo_needs_approval_asks_chris(self):
        self.check("fifo", na(green="t1s2"), "ask_chris")

    def test_log_only_fifo_creative_qc_human(self):
        self.swap("fifo")
        body = self.timed(qc())
        self.assertEqual(body["decision"], "human")
        # creative_qc without a watch receipt already returns human before the cap read; either way it must
        # not hang and must not pass
        self.assertIn(body["reason"], ("decisions_log_invalid", "no_full_watch_receipt"))

    def test_budget_off_fifo_still_fails_closed_fast(self):
        self.cfg["budget_check"] = {"mode": "off"}
        self.check("fifo", cg(green="t1s2"), "hold")

    def test_readers_directly(self):
        self.swap("fifo")
        t0 = time.monotonic()
        with self.assertRaises(cost.DecisionsLogInvalid):
            cost.spent_cents(self.dec)
        with self.assertRaises(history.HistoryUnreadable):
            history.prior_stop_holds(self.dec, ("retry", "t1s2"))
        self.assertLess(time.monotonic() - t0, 1.0)
        self.dec.unlink()
        os.symlink(Path(self.tmp.name) / "real-decisions.jsonl", self.dec)
        with self.assertRaises(cost.DecisionsLogInvalid):
            cost.spent_cents(self.dec)
        with self.assertRaises(history.HistoryUnreadable):
            history.prior_stop_holds(self.dec, ("retry", "t1s2"))

    def test_regular_and_missing_unchanged(self):
        self.assertIsInstance(cost.spent_cents(self.dec), float)
        self.dec.unlink()
        self.assertEqual(cost.spent_cents(self.dec), 0.0)


class TestR2L1RevokedWhitespace(BudgetBase):
    def test_whitespace_kinds_revoke(self):
        for kind in (" revoked", "revoked ", "revoked\t", "revoke ", " Revoke "):
            r = greens.Registry([{"id": "t1s2", "kind": "green"}, {"id": "t2070u", "kind": "standing"},
                                 {"id": "t1s2", "kind": kind}, {"id": "t2070u", "kind": kind}])
            self.assertEqual(r.check("t1s2")[0], "not_recorded", repr(kind))
            self.assertEqual(r.check("t2070u")[0], "not_recorded", repr(kind))


class TestR2L2MissingLeversUnderEnforce(R3Base):
    def test_missing_or_empty_levers_under_enforce_fails_closed(self):
        self.cfg["budget_check"].update(mode="enforce")
        for lv in (None, "missing", {}):
            if lv == "missing":
                self.cfg["budget_check"].pop("levers", None)
            else:
                self.cfg["budget_check"]["levers"] = lv
            body = self.go(cg(green="t1s2"))
            self.assertEqual(body["choice"], "hold", lv)
            self.assertEqual(body["gate_reason"], "budget_config_invalid", lv)

    def test_missing_levers_under_log_only_ok(self):
        self.cfg["budget_check"].pop("levers", None)
        self.assertEqual(self.go(cg(green="t1s2"))["choice"], "proceed")


class TestR2L5ConfidenceRange(BudgetBase):
    def test_none_and_out_of_range_ask_chris(self):
        for g in ("", "t1s2", "t2070u"):
            for c in (None, 1.5, -0.1, 100, "1.5"):
                got = router.decide_ex("costly_action_gate", g, "proceed_full", c, 0.70, 0.5)
                self.assertEqual(got, ("ask_chris", "invalid_confidence"), (g, c))

    def test_numeric_string_in_range_still_banded(self):
        self.assertEqual(router.decide_ex("costly_action_gate", "t1s2", "proceed_full", "0.9", 0.70, 0.5)[0],
                         "proceed")

    def test_needs_approval_green_none_unchanged(self):
        self.assertEqual(router.decide_ex("needs_approval", "t1s2", "proceed_full", None, 0.70, 0.5)[0], "proceed")


class TestR2M1OtherRouteReaders(R3Base):
    def test_fifo_greens_registry_fails_closed_fast(self):
        gp = Path(os.environ["JEV_GREENS_PATH"])
        gp.unlink()
        os.mkfifo(gp)
        body = self.timed(na(green="t1s2"))
        self.assertEqual(body["choice"], "ask_chris")

    def test_fifo_profile_json_does_not_hang(self):
        pf = self.profiles / "id0" / "profile.json"
        pf.unlink()
        os.mkfifo(pf)
        self.cfg["budget_check"]["exemptions"].append("caller:Loop")
        self.timed(cg(green="t1s2"))
