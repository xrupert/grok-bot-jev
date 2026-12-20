"""Hole 14 (Fleet Rules v2): a named recorded green may proceed when Jev is down.
Staged 2026-12-03, reworked 2026-12-04 to Chris's green t4046s16817 item 7: "let send, publish, spend and
delete proceed when Jev is down." Every jev_down proceed writes a jev_down decision row (router log API) and
queues one same-day notice line for Primo to relay to Chris. Mocked API only; no paid calls.
Unchanged: no named recorded green still fails closed; an explicit Hard rail class still fails closed.
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from src import cli, jev_client, router
from tests.test_cli_harness import _fake_result  # noqa: F401
from tests.test_jevfix2_20261116 import Enforce, cg, na


def timeout_cli(harness, state):
    with mock.patch.object(router, "system_one", side_effect=jev_client.JevTimeout("3s")):
        return harness.run_cli(state)


class TestJevDownProceed(Enforce):
    def test_recorded_green_on_costly_gate_proceeds(self):
        """Also checks the notice for a costly_action_gate send."""
        rc, out, err = timeout_cli(self, cg(green="t1s2", action="send"))
        self.assertEqual(rc, 0, err)
        body = json.loads(out)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body.get("gate_reason") or body.get("reason"), "jev_down")
        row = self.decisions()[-1]
        self.assertEqual(row["choice"], "proceed")
        self.assertEqual(row["reason"], "jev_down")
        self.assertEqual(row["acted_on"], "jev_down")
        self.assertEqual(row["error"], "jev_timeout")
        self.assertEqual(row["green_status"], "valid")
        self.assertEqual(len(self.notices()), 1)

    def test_standing_green_proceeds(self):
        rc, out, _ = timeout_cli(self, cg(green="standing t2070u", action="send"))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["choice"], "proceed")
        self.assertEqual(self.decisions()[-1]["reason"], "jev_down")
        self.assertEqual(self.decisions()[-1]["green_status"], "standing")

    def test_api_error_and_missing_key_also_proceed(self):
        with mock.patch.object(router, "system_one", side_effect=RuntimeError("upstream boom")):
            rc, out, err = self.run_cli(cg(green="t1s2", action="send"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["choice"], "proceed")
        row = self.decisions()[-1]
        self.assertEqual(row["reason"], "jev_down")
        self.assertTrue(row["error"].startswith("jev_error:RuntimeError"))

        with mock.patch.object(router, "system_one", side_effect=router.MissingKeyError("x")):
            rc, out, err = self.run_cli(cg(green="t1s2", action="send"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["choice"], "proceed")
        self.assertEqual(self.decisions()[-1]["reason"], "jev_down")
        self.assertEqual(self.decisions()[-1]["error"], "key_missing")

    def test_precheck_key_missing_with_named_green_proceeds(self):
        with mock.patch.object(router, "key_present", return_value=False), \
             mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            rc, out, err = self.run_cli(cg(green="t1s2", action="send"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["choice"], "proceed")
        row = self.decisions()[-1]
        self.assertEqual(row["reason"], "jev_down")
        self.assertEqual(row["error"], "precheck:key_missing")
        self.assertEqual(row["acted_on"], "jev_down")


class TestJevDownSendPublishSpendDeleteProceed(Enforce):
    """t4046s16817 item 7: send, publish, spend and delete proceed when Jev is down, with row + notice."""

    def test_each_proceeds_with_row_and_notice(self):
        for i, action in enumerate(("send", "publish", "spend", "delete"), 1):
            rc, out, err = timeout_cli(self, na(green="t1s2", action=action))
            self.assertEqual(rc, 0, (action, err))
            body = json.loads(out)
            self.assertEqual(body["choice"], "proceed", action)
            self.assertEqual(body.get("gate_reason"), "jev_down", action)
            row = self.decisions()[-1]
            self.assertEqual((row["choice"], row["reason"], row["acted_on"]), ("proceed", "jev_down", "jev_down"), action)
            self.assertEqual(row["error"], "jev_timeout", action)
            self.assertEqual(row["action"], action)
            self.assertTrue(row["notice_queued"], action)
            n = self.notices()
            self.assertEqual(len(n), i, action)
            last = n[-1]
            self.assertEqual(last["kind"], "jev_down_notice")
            self.assertEqual((last["to"], last["via"], last["due"]), ("Chris", "Primo", "same_day"))
            self.assertEqual(last["action"], action)
            self.assertEqual(last["green_id"], "t1s2")
            self.assertEqual(last["error"], "jev_timeout")
            self.assertEqual(last["input_hash"], row["input_hash"])
            self.assertEqual(last["status"], "queued")
            self.assertRegex(last["date_et"], r"^\d{4}-\d{2}-\d{2}$")
            self.assertIn(action, last["line"])
            self.assertNotIn("\u2014", last["line"])

    def test_standing_green_spend_and_key_missing_paths_also_notice(self):
        rc, out, _ = timeout_cli(self, na(green="standing t2070u", action="spend"))
        self.assertEqual((rc, json.loads(out)["choice"]), (0, "proceed"))
        with mock.patch.object(router, "system_one", side_effect=router.MissingKeyError("x")):
            rc, out, _ = self.run_cli(na(green="t1s2", action="send"))
        self.assertEqual((rc, json.loads(out)["choice"]), (0, "proceed"))
        with mock.patch.object(router, "key_present", return_value=False), \
             mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            rc, out, _ = self.run_cli(na(green="t1s2", action="delete"))
        self.assertEqual((rc, json.loads(out)["choice"]), (0, "proceed"))
        self.assertEqual([n["error"] for n in self.notices()], ["jev_timeout", "key_missing", "precheck:key_missing"])
        self.assertEqual([r["reason"] for r in self.decisions()[-3:]], ["jev_down"] * 3)

    def test_notice_queue_unwritable_still_proceeds_and_row_says_so(self):
        self.cfg["logging"]["jev_down_notice_path"] = "/proc/no-such-dir/q.jsonl"
        rc, out, err = timeout_cli(self, na(green="t1s2", action="publish"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["choice"], "proceed")
        row = self.decisions()[-1]
        self.assertEqual(row["reason"], "jev_down")
        self.assertFalse(row["notice_queued"])
        self.assertTrue(row["notice_error"])

    def test_normal_jev_path_writes_no_notice(self):
        with mock.patch.object(router, "system_one", return_value=_fake_result("account", 0.9)):
            rc, out, _ = self.run_cli(na(green="t1s2", action="publish"))
        self.assertEqual(json.loads(out)["choice"], "proceed")
        self.assertEqual(self.notices(), [])
        self.assertNotIn("notice_queued", self.decisions()[-1])

    def test_fail_closed_paths_write_no_notice(self):
        timeout_cli(self, na(green="", action="send"))
        timeout_cli(self, cg(green="t1s2", action="draft", action_class="Hard rail"))
        self.assertEqual(self.notices(), [])


class TestJevDownStillFailClosed(Enforce):
    def test_no_green_or_unrecorded_still_fails_closed(self):
        for st, want in (
            (cg(), "hold"),
            (cg(green="t9999s9999"), "hold"),
            (na(green=""), "ask_chris"),
        ):
            rc, out, _ = timeout_cli(self, st)
            self.assertEqual(rc, cli.EXIT_JEV_ERROR, st)
            self.assertEqual(json.loads(out)["choice"], want)
            row = self.decisions()[-1]
            self.assertEqual(row["acted_on"], "fail_closed")
            self.assertNotEqual(row["reason"], "jev_down")

    def test_hard_rail_class_stays_fail_closed(self):
        st = cg(green="t1s2", action="draft", action_class="Hard rail")
        rc, out, _ = timeout_cli(self, st)
        self.assertEqual(rc, cli.EXIT_JEV_ERROR)
        self.assertEqual(json.loads(out)["choice"], "hold")
        row = self.decisions()[-1]
        self.assertEqual(row["acted_on"], "fail_closed")
        self.assertNotEqual(row["reason"], "jev_down")


if __name__ == "__main__":
    unittest.main()
