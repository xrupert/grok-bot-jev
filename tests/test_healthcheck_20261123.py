"""Karen 11/23 routine healthcheck fixes. Mocked API only; no paid calls.
TDD for: required-field errors, committed_cents on every row, caller alias
normalization on write, additive backfill tags that weekly counts can skip.
"""
from __future__ import annotations

import io
import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from src import cli, cost, router
from tests.test_cli_harness import Base, _fake_result
from tests.test_jevfix2_20261116 import Enforce, _result_with_usage, cg, na

REQUIRED_FIELDS_PHRASE = "required fields: caller, action, goal"


class T1RequiredFields(Enforce):
    def run_raw(self, arg: str):
        out, err = io.StringIO(), io.StringIO()
        from contextlib import redirect_stderr, redirect_stdout
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main([arg])
        return rc, out.getvalue(), err.getvalue()

    def test_bad_input_prints_required_fields(self):
        rc, out, err = self.run_raw("not-json")
        self.assertEqual(rc, cli.EXIT_USAGE)
        self.assertIn("bad_input", out + err)
        self.assertIn(REQUIRED_FIELDS_PHRASE, err)

    def test_missing_caller_is_rejected_with_required_fields(self):
        for caller in (None, "", "  ", "unknown"):
            st = {"decision_type": "costly_action_gate", "context": {"goal": "open browser", "action": "browser"}}
            if caller is not None:
                st["caller"] = caller
            with mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
                rc, out, err = self.run_cli(st)
            self.assertEqual(rc, cli.EXIT_USAGE, (caller, err, out))
            self.assertIn(REQUIRED_FIELDS_PHRASE, err)
            row = self.decisions()[-1]
            self.assertEqual(row["error"], "caller_required")
            self.assertEqual(row["acted_on"], "fail_closed")

    def test_missing_goal_prints_required_fields(self):
        rc, out, err = self.run_cli({"decision_type": "costly_action_gate", "caller": "Loop",
                                     "context": {"action": "browser", "goal": " "}})
        self.assertEqual(rc, cli.EXIT_USAGE)
        self.assertIn("goal_required", out + err)
        self.assertIn(REQUIRED_FIELDS_PHRASE, err)
        self.assertEqual(self.decisions()[-1]["error"], "goal_required")

    def test_missing_action_soft_mode_warns_and_does_not_reject(self):
        self.cfg["required_fields"] = "soft"
        rc, out, err = self.call(cg())  # cg() has goal + caller, no action
        self.assertEqual(rc, 0, err)
        self.assertIn("missing action", err.lower())
        self.assertIn(REQUIRED_FIELDS_PHRASE, err)
        body = json.loads(out)
        self.assertNotEqual(body.get("error"), "action_required")
        row = self.decisions()[-1]
        self.assertEqual(row.get("warning"), "missing_action")
        self.assertNotEqual(row.get("error"), "action_required")

    def test_missing_action_enforce_mode_rejects(self):
        self.cfg["required_fields"] = "enforce"
        with mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            rc, out, err = self.run_cli(cg())
        self.assertEqual(rc, cli.EXIT_USAGE, err)
        self.assertIn(REQUIRED_FIELDS_PHRASE, err)
        self.assertEqual(self.decisions()[-1]["error"], "action_required")


class T2CommittedCents(Enforce):
    def test_committed_cents_is_actual_cost_on_jev_row(self):
        self.call(cg(action="browser"), _result_with_usage(tin=1_000_000, tout=10))
        row = self.decisions()[-1]
        self.assertAlmostEqual(row["cost_cents"], 4.2)
        self.assertAlmostEqual(row["committed_cents"], 4.2)

    def test_committed_cents_is_zero_when_no_jev_cost(self):
        with mock.patch.object(router, "key_present", return_value=False):
            self.run_cli(cg(action="browser"))
        row = self.decisions()[-1]
        self.assertEqual(row["committed_cents"], 0)
        self.assertTrue(row["error"])

    def test_estimate_is_not_booked_as_committed(self):
        self.call(cg(action="browser", est_cost_cents=40), _result_with_usage(tin=1200, tout=40))
        row = self.decisions()[-1]
        self.assertLess(row["committed_cents"], 1)
        self.assertAlmostEqual(row["committed_cents"], row["cost_cents"])
        self.assertNotEqual(row["committed_cents"], 40)

    def test_cap_still_sums_cost_cents_only(self):
        p = Path(self.tmp.name) / "d.jsonl"
        p.write_text("\n".join([
            json.dumps({"cost_cents": 26.051, "committed_cents": 0, "ts": "2026-11-16T10:00:00-05:00"}),
            json.dumps({"cost_cents": 0.0026, "committed_cents": 50.0, "ts": "2026-11-17T12:46:00-05:00"}),
            json.dumps({"committed_cents": 50.0, "ts": "2026-11-17T12:46:10-05:00"}),
            json.dumps({"event": "correction", "cost_cents": 9, "ts": "2026-11-17T13:00:00-05:00"}),
        ]) + "\n")
        now = datetime(2026, 11, 17, 18, 0, tzinfo=timezone.utc)
        self.assertAlmostEqual(cost.spent_cents(p, "calendar_month_et", now), 26.0536)


class T3CallerAliases(Enforce):
    def test_aliases_normalize_on_write(self):
        from src.callers import canonical_caller
        mapping = {
            "engineer": "Engineer",
            "Engineer": "Engineer",
            "Grok Bot engineer": "Engineer",
            "motion-director": "Motion Director",
            "Motion Director": "Motion Director",
            "grok-bot-video-studio": "Grok Bot Video Studio",
            "Grok Bot Video Studio": "Grok Bot Video Studio",
            "Studio": "Grok Bot Video Studio",
            "XAccountCrew": "X Account Crew",
            "X Account Crew · X growth + content": "X Account Crew",
            "X Account Crew": "X Account Crew",
        }
        for raw, want in mapping.items():
            self.assertEqual(canonical_caller(raw), want, raw)

    def test_test_callers_are_not_folded_into_engineer(self):
        from src.callers import canonical_caller
        self.assertEqual(canonical_caller("Engineer-test"), "Engineer-test")
        self.assertEqual(canonical_caller("engineer-test"), "engineer-test")

    def test_unknown_names_pass_through(self):
        from src.callers import canonical_caller
        self.assertEqual(canonical_caller("Primo"), "Primo")
        self.assertEqual(canonical_caller("Loop"), "Loop")

    def test_cli_writes_canonical_caller(self):
        self.call({**cg(action="browser"), "caller": "motion-director"}, _fake_result("coding", 0.9))
        self.assertEqual(self.decisions()[-1]["caller"], "Motion Director")

    def test_handoff_normalizes_from_and_to(self):
        out, err = io.StringIO(), io.StringIO()
        from contextlib import redirect_stderr, redirect_stdout
        argv = ["handoff", "--from", "XAccountCrew", "--to", "engineer", "--job", "test handoff"]
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(argv)
        self.assertEqual(rc, 0, err)
        row = self.decisions()[-1]
        self.assertEqual(row["caller"], "X Account Crew")
        self.assertEqual(row["target"], "Engineer")


class T4BackfillTags(unittest.TestCase):
    def test_tagged_rows_are_skipped_and_ledger_is_unchanged(self):
        from src import backfill
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            ledger = Path(d) / "decisions.jsonl"
            tags = Path(d) / "backfill-tags.jsonl"
            rows = [
                {"ts": "2026-11-20T18:02:16.802143+00:00", "caller": "Primo", "decision_type": "handoff",
                 "action": "handoff", "job": "Start logging handoffs; backfill 18 watch handoffs",
                 "cost_cents": 0},
                {"ts": "2026-11-20T18:02:18.744330+00:00", "caller": "Creative Ops MGR",
                 "decision_type": "costly_action_gate", "action": "", "cost_cents": 0.002},
                {"ts": "2026-11-20T18:02:20.000000+00:00", "caller": "Abathur", "decision_type": "handoff",
                 "action": "handoff", "job": "BACKFILL orig 2026-10-29 14:31 ET: breaking-news",
                 "cost_cents": 0},
                {"ts": "2026-11-22T12:00:00+00:00", "caller": "Loop", "decision_type": "costly_action_gate",
                 "action": "browser", "cost_cents": 0.01},
            ]
            ledger.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            before = ledger.read_bytes()
            written = backfill.tag_rows(ledger, tags, selector=backfill.is_20261120_backfill_handoff)
            after = ledger.read_bytes()
            self.assertEqual(before, after)
            self.assertEqual(written, 2)
            kept = list(backfill.iter_rows(ledger, tags_path=tags, skip_backfill=True))
            self.assertEqual([r["caller"] for r in kept], ["Creative Ops MGR", "Loop"])
            all_rows = list(backfill.iter_rows(ledger, tags_path=tags, skip_backfill=False))
            self.assertEqual(len(all_rows), 4)

    def test_sidecar_does_not_delete_source_rows(self):
        from src import backfill
        p = Path(__file__).resolve().parents[1] / "config" / "backfill-tags.jsonl"
        self.assertTrue(p.exists(), "config/backfill-tags.jsonl must exist")
        tags = list(backfill.load_tags(p))
        self.assertEqual(len(tags), 307)
        self.assertTrue(all(t.get("tag") == "backfill" for t in tags))
