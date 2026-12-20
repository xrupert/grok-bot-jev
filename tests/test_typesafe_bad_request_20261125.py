"""Regression for Loop's 2026-11-25 7:20 PM ET costly_action_gate TypeSafe 400.

The live call (decisions.jsonl line 1649) failed closed with only
jev_error:TypeSafeBadRequestError on the ledger, so the 400 body was lost.
Mocked API only; no paid calls.
"""
from __future__ import annotations

import json
from unittest import mock

import httpx2
from typesafe_sdk import TypeSafeBadRequestError

from src import cli, router
from tests.test_cli_harness import _fake_result
from tests.test_jevfix2_20261116 import Enforce, cg


def _ts_400(body=None, request_id="req-test-001"):
    headers = httpx2.Headers({"x-typesafe-request-id": request_id})
    return TypeSafeBadRequestError(400, body or {"detail": {"error_type": "max_tokens_exceeded"}}, headers)


def _loop_firecheck(*, prior_error="", goal=None, green="t3505s14409 t3489s14308"):
    return {
        "decision_type": "costly_action_gate",
        "caller": "Loop",
        "account_id": "fleet",
        "context": {
            "goal": goal or (
                "Read-only fire-check: confirm Burrow Stat Drop is live on Dirt Canon "
                "Facebook Reel, TikTok, and Instagram Reel. No post, edit, reschedule, or delete."
            ),
            "action": "browser",
            "cached_artifact": False,
            "prior_error": prior_error,
            "same_error_count": 0,
            "sources_planned": 0,
            "est_cost_cents": 0,
            "green": green,
        },
        "options": ["proceed", "hold", "ask_chris", "cheaper_lane"],
        "rubric_id": "fleet-gate-v1",
        "budget_cents_cap": 50,
    }


class TTypeSafeBadRequest(Enforce):
    def setUp(self):
        super().setUp()
        self.greens_path.write_text(
            self.greens_path.read_text(encoding="utf-8")
            + '  - {id: "t3505s14409", kind: green, source: "test", added_by: "test", added: "2026-11-25"}\n'
            + '  - {id: "t3489s14308", kind: green, source: "test", added_by: "test", added: "2026-11-25"}\n',
            encoding="utf-8",
        )

    def test_bad_request_error_body_is_logged_and_named_green_proceeds(self):
        # action=browser is outside Chris's four jev_down verbs, so a Jev 400
        # with recorded greens now fails closed. The 400 body must still be logged.
        exc = _ts_400()
        with mock.patch.object(router, "system_one", side_effect=exc):
            rc, out, err = self.run_cli(_loop_firecheck())
        self.assertEqual(rc, cli.EXIT_JEV_ERROR)
        body = json.loads(out)
        self.assertEqual(body["choice"], "hold")
        row = self.decisions()[-1]
        self.assertEqual(row["choice"], "hold")
        self.assertEqual(row["acted_on"], "fail_closed")
        self.assertNotEqual(row["reason"], "jev_down")
        self.assertEqual(row["cost_reason"], "jev_call_failed")
        self.assertTrue(row["error"].startswith("jev_error:TypeSafeBadRequestError"))
        self.assertIn("max_tokens_exceeded", row["error"])
        self.assertIn("400", row["error"])
        self.assertNotIn("Authorization", row["error"])
        self.assertNotIn("api_key", row["error"].lower())

    def test_oversized_prior_error_is_capped_and_valid_green_proceeds(self):
        huge = "<html>" + ("x" * 200_000) + "</html>"
        captured = {}

        def capture(state, questions, **kw):
            captured["state"] = state
            return _fake_result("browser", 0.9)

        with mock.patch.object(router, "system_one", side_effect=capture):
            rc, out, err = self.run_cli(_loop_firecheck(prior_error=huge))
        self.assertEqual(rc, 0, err + out)
        body = json.loads(out)
        self.assertEqual(body["choice"], "proceed")
        self.assertIn("state", captured)
        prior = captured["state"]["prior_error"]
        # Stay well under TypeSafe's 32k-token default (state + one question).
        self.assertLessEqual(len(prior), 8000)
        self.assertTrue(prior.startswith("<html>"))
        self.assertLess(len(prior), len(huge))
        self.assertEqual(getattr(router, "JEV_STATE_STR_MAX", 8000), 8000)
        row = self.decisions()[-1]
        self.assertEqual(row["choice"], "proceed")
        self.assertEqual(row["green_status"], "valid")
        self.assertEqual(row["green_id"], "t3505s14409")
        self.assertNotEqual(row["acted_on"], "fail_closed")

    def test_fail_closed_on_real_error_is_unchanged(self):
        with mock.patch.object(router, "system_one", side_effect=RuntimeError("upstream boom")):
            rc, out, _ = self.run_cli(cg(action="browser"))
        self.assertEqual(rc, cli.EXIT_JEV_ERROR)
        self.assertEqual(json.loads(out)["choice"], "hold")
        row = self.decisions()[-1]
        self.assertEqual((row["choice"], row["acted_on"]), ("hold", "fail_closed"))
        self.assertTrue(row["error"].startswith("jev_error:RuntimeError"))
