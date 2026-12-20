"""A3 sandbox: replay of A2 fixtures 03, 04, 05 (copied unchanged from the audit folder).
Label: sandbox. Mocked Jev, $0."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from src import history, router
from tests.test_cli_harness import Base, _fake_result

A2 = Path(__file__).parent / "fixtures" / "a2"
GREEN = "chris-20261128-0814-item6-bih-1208-rebuild"


class A2Replay(Base):
    def setUp(self):
        super().setUp()
        self.cfg["gate"] = "enforce"
        self.greens_path.write_text(self.greens_path.read_text() +
            f'  - {{id: "{GREEN}", kind: green, source: "fixture", added_by: "test", added: "2026-11-28"}}\n'
            '  - {id: "t4033u", kind: green, source: "fixture", added_by: "test", added: "2026-12-03"}\n')
        self.dec = Path(self.tmp.name) / "decisions.jsonl"

    def replay(self, fixture, caller, now_iso):
        self.dec.write_text((A2 / fixture / "history.jsonl").read_text())
        now = history._parse_ts(now_iso)
        state = {"decision_type": "costly_action_gate", "caller": caller, "action": "retry",
                 "context": {"goal": "retry the rebuild", "green": GREEN}}  # no count, no prior_error
        with mock.patch.object(router, "_now", lambda: now), \
             mock.patch.object(router, "system_one", return_value=_fake_result("coding", 0.9)) as m:
            rc, out, err = self.run_cli(state)
        return json.loads(out), m

    def test_fixture_03_L1876_holds(self):
        body, m = self.replay("03-jev-stopretry-L1876-hold", "Creative Ops MGR", "2026-11-28T13:20:00+00:00")
        self.assertEqual(body["choice"], "hold"); self.assertIn("stop_retry", body["gate_reason"]); m.assert_not_called()

    def test_fixture_04_L1893_holds_8_min_later(self):
        body, _ = self.replay("04-jev-stopretry-L1893-proceed-8min-later", "Tuber", "2026-11-28T13:24:40.836299+00:00")
        self.assertEqual(body["choice"], "hold"); self.assertIn("stop_retry", body["gate_reason"])

    def test_fixture_05_planted_calls(self):
        cases = {c["name"]: c for c in json.loads((A2 / "05-jev-caller-errors" / "cases.json").read_text())["planted_calls"]}
        with mock.patch.object(router, "system_one", return_value=_fake_result("coding", 0.9)):
            rc, out, err = self.run_cli(cases["missing caller"]["json"])
            self.assertEqual(rc, 2); self.assertEqual(json.loads(out)["error"], "caller_required")
            rc, out, err = self.run_cli(cases["missing goal"]["json"])
            self.assertEqual(rc, 2); b = json.loads(out); self.assertEqual(b["error"], "goal_required")
            self.assertIn("goal", err)
            rc, out, err = self.run_cli(cases["green_id instead of green"]["json"])
            b = json.loads(out)
            self.assertNotEqual(b["choice"], "proceed_by_green")
            self.assertEqual(b["green_status"], "none")  # not counted as a green
            self.assertTrue(any("named 'green'" in h for h in b["hints"]))
            rc, out, err = self.run_cli(cases["clean control"]["json"])
            b = json.loads(out); self.assertEqual(rc, 0); self.assertNotIn("error", b); self.assertEqual(b["green_status"], "valid")
            self.assertNotIn("hints", b)


if __name__ == "__main__":
    unittest.main()
