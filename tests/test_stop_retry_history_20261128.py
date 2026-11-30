"""Stop-retry history lookup (ENG-61, Chris green chris-20261130-0805-item9-jev-retry-fix-build).

Regression for L1876 (Creative Ops, same_error_count=1, hold) and L1893 (Tuber,
same_error_count=0, stop_retry noul 0.57, same item6 green). Mocked API only, temp
decisions file, no live log and no paid calls.

same_error_count is derived from prior green_but_stop_retry / stop_retry holds on the
same green, across callers. max(provided, looked_up). Test rows and empty greens are
ignored. Lookup applies only when the current action is retry or a job_id is present.
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src import router
from tests.test_cli_harness import Base, _fake_result

ITEM6 = "chris-20261128-0814-item6-bih-1208-rebuild"
T3590 = "t3590u"

EXTRA_GREENS = f"""
  - {{id: "{ITEM6}", kind: green, source: "test", added_by: "test", added: "2026-11-28"}}
  - {{id: "{T3590}", kind: green, source: "test", added_by: "test", added: "2026-11-26"}}
"""


def _stop_result(intent="coding", conf=0.64, stop_n=0.57):
    r = _fake_result(intent, conf)
    r.nouls["stop_retry"] = SimpleNamespace(noul=stop_n)
    return r


class TestStopRetryHistory(Base):
    def setUp(self):
        super().setUp()
        self.cfg["gate"] = "enforce"
        self.greens_path.write_text(self.greens_path.read_text(encoding="utf-8") + EXTRA_GREENS,
                                    encoding="utf-8")
        self.dec_path = Path(self.tmp.name) / "decisions.jsonl"

    def _seed(self, row: dict) -> None:
        with self.dec_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def _seed_hold(self, green: str, *, caller="Creative Ops MGR", action="retry",
                   test=None, job_id=None, reason="green_but_stop_retry") -> None:
        row = {
            "caller": caller,
            "decision_type": "costly_action_gate",
            "action": action,
            "choice": "hold",
            "reason": reason,
            "green": green,
            "green_id": green,
        }
        if test is not None:
            row["test"] = test
        if job_id:
            row["job_id"] = job_id
        self._seed(row)

    def _route(self, *, caller, green, action="retry", count=0, job_id=None,
               intent="coding", conf=0.64, stop_n=0.57, goal="rebuild"):
        state = {
            "decision_type": "costly_action_gate",
            "caller": caller,
            "context": {
                "goal": goal,
                "action": action,
                "green": green,
                "same_error_count": count,
            },
        }
        if job_id:
            state["context"]["job_id"] = job_id
        with mock.patch.object(router, "system_one", return_value=_stop_result(intent, conf, stop_n)):
            rc, out, err = self.run_cli(state)
        self.assertEqual(rc, 0, err or out)
        return json.loads(out)

    def test_l1876_provided_count_1_holds(self):
        # L1876: Creative Ops sent same_error_count=1, stop_retry noul 0.77, item6 green.
        body = self._route(caller="Creative Ops MGR", green=ITEM6, count=1,
                           intent="account", conf=0.73, stop_n=0.77,
                           goal="Send Tuber the $0 rebuild of the 12/8 Bet in History newsreel")
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")
        self.assertIn("same_error_count=1", body["reason"])

    def test_l1893_count_0_holds_when_history_shows_prior_failure(self):
        # L1876 landed first (hold). L1893 Tuber used count=0 and stop_retry noul 0.57
        # on the same green; history must raise the count so the hold sticks.
        self._seed_hold(ITEM6, caller="Creative Ops MGR", action="retry")
        body = self._route(caller="Tuber", green=ITEM6, count=0,
                           intent="coding", conf=0.64, stop_n=0.57,
                           goal="$0 local logo-only rebuild of 12/8 BiH newsreel")
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")
        self.assertIn("same_error_count=1", body["reason"])

    def test_different_green_does_not_inherit_hold(self):
        # L1729 is t3590u; item6 is a new id and must not auto-pin it (or vice versa).
        self._seed_hold(ITEM6, caller="Creative Ops MGR")
        body = self._route(caller="Tuber", green=T3590, count=0, stop_n=0.57, conf=0.64)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body["gate_reason"], "green_valid")
        self.assertEqual(body["action"], "proceed_full")

    def test_provided_count_is_not_reduced(self):
        self._seed_hold(ITEM6)
        body = self._route(caller="Tuber", green=ITEM6, count=2, stop_n=0.57)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertIn("same_error_count=2", body["reason"])

    def test_test_rows_are_ignored(self):
        self._seed_hold(ITEM6, test=True)
        body = self._route(caller="Tuber", green=ITEM6, count=0, stop_n=0.57)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body["gate_reason"], "green_valid")
        self.assertEqual(body["action"], "proceed_full")

    def test_empty_green_does_not_scan_log(self):
        self._seed_hold(ITEM6)
        self._seed({"choice": "hold", "reason": "green_but_stop_retry", "green": "", "action": "retry"})
        body = self._route(caller="Tuber", green="", count=0, stop_n=0.57, conf=0.9)
        self.assertNotEqual(body["action"], "stop_retry")
        self.assertNotEqual(body["choice"], "hold")

    def test_non_retry_without_job_id_does_not_use_history(self):
        self._seed_hold(ITEM6, action="retry")
        body = self._route(caller="Tuber", green=ITEM6, action="file_edit", count=0, stop_n=0.57)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body["gate_reason"], "green_valid")
        self.assertEqual(body["action"], "proceed_full")

    def test_job_id_match_applies_even_when_action_is_not_retry(self):
        self._seed_hold(ITEM6, action="retry", job_id="bih-1208")
        body = self._route(caller="Tuber", green=ITEM6, action="file_edit", count=0,
                           job_id="bih-1208", stop_n=0.57)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")

    def test_job_id_mismatch_does_not_inherit_hold(self):
        self._seed_hold(ITEM6, action="retry", job_id="bih-1208")
        body = self._route(caller="Tuber", green=ITEM6, action="retry", count=0,
                           job_id="other-job", stop_n=0.57)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body["gate_reason"], "green_valid")

    def test_named_green_keeps_stop_retry_hold(self):
        # Existing decide() contract: a green approves the action, it does not clear a retry loop.
        self.assertEqual(router.decide("needs_approval", "t1s2", "stop_retry", 0.9, 0.70), "hold")


class TestPriorSameErrorCountHelper(Base):
    def setUp(self):
        super().setUp()
        self.dec_path = Path(self.tmp.name) / "decisions.jsonl"

    def _seed(self, row: dict) -> None:
        with self.dec_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def test_skips_unparsable_lines_and_missing_file(self):
        missing = Path(self.tmp.name) / "nope.jsonl"
        self.assertEqual(router.prior_same_error_count(missing, ITEM6, action="retry"), 0)
        self.dec_path.write_text("2026-11-05T21:21:05Z not-json\n", encoding="utf-8")
        self._seed({"green_id": ITEM6, "action": "retry", "choice": "hold",
                    "reason": "green_but_stop_retry"})
        self.assertEqual(router.prior_same_error_count(self.dec_path, ITEM6, action="retry"), 1)

    def test_empty_green_is_zero_without_scanning(self):
        self._seed({"green_id": ITEM6, "action": "retry", "choice": "hold",
                    "reason": "green_but_stop_retry"})
        self.assertEqual(router.prior_same_error_count(self.dec_path, "", action="retry"), 0)
        self.assertEqual(router.prior_same_error_count(self.dec_path, None, action="retry"), 0)
