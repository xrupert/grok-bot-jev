"""A3 sandbox tests (2026-12-03, Engineer, Chris green t4033u). Mocked Jev, no network, $0.
Replays real decisions L1876 (hold, green_but_stop_retry) and L1893 (second caller, proceeded)."""
from __future__ import annotations

import json
import os
import shutil
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from src import cli, hints, history, router
from tests.test_cli_harness import Base, _fake_result

FIX = Path(__file__).parent / "fixtures" / "replay_L1876_L1893.jsonl"
GREEN = "chris-20261128-0814-item6-bih-1208-rebuild"
ROWS = [json.loads(l) for l in FIX.read_text().splitlines()]
T1876 = history._parse_ts(ROWS[0]["ts"])
T1893 = history._parse_ts(ROWS[1]["ts"])


def retry_state(caller="Tuber", **ctx):
    return {"decision_type": "costly_action_gate", "caller": caller, "action": "retry",
            "context": {"goal": "retry the 12/08 rebuild render", "green": GREEN, **ctx}}


class _ReplayHarness(Base):
    def setUp(self):
        super().setUp()
        self.cfg["gate"] = "enforce"
        self.greens_path.write_text(self.greens_path.read_text() +
            f'  - {{id: "{GREEN}", kind: green, source: "fixture", added_by: "test", added: "2026-11-28"}}\n'
            '  - {id: "t9999u", kind: green, source: "fixture", added_by: "test", added: "2026-11-28"}\n')
        self.dec = Path(self.tmp.name) / "decisions.jsonl"
        self.dec.write_text(FIX.read_text().splitlines()[0] + "\n")  # only L1876 is history
        self.now = T1893
        p = mock.patch.object(router, "_now", lambda: self.now); p.start(); self.addCleanup(p.stop)

    def call(self, state, jev_proceeds=True):
        with mock.patch.object(router, "system_one", return_value=_fake_result("coding", 0.9)) as m:
            rc, out, err = self.run_cli(state)
        return rc, json.loads(out), m

class Replay(_ReplayHarness):
    def test_01_L1876_row_is_a_stop_retry_hold(self):
        self.assertEqual((ROWS[0]["choice"], ROWS[0]["reason"]), ("hold", "green_but_stop_retry"))

    def test_02_L1893_replay_holds(self):
        rc, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history")
        m.assert_not_called()  # code rule, $0
        self.assertEqual(self.decisions()[-1]["reason"], "stop_retry_history")

    def test_03_omitting_count_cannot_clear(self):
        for ctx in ({}, {"same_error_count": 0}, {"prior_error": ""}, {"same_error_count": "0"}):
            _, body, _ = self.call(retry_state("Tuber", **ctx))
            self.assertEqual(body["choice"], "hold", ctx)

    def test_04_other_caller_name_cannot_clear(self):
        for c in ("Tuber", "Loop", "Creative Ops MGR", "someone new"):
            _, body, _ = self.call(retry_state(c))
            self.assertEqual(body["choice"], "hold", c)

    def test_05_reasking_keeps_hold(self):
        for _ in range(3):
            _, body, _ = self.call(retry_state("Tuber"))
            self.assertEqual(body["choice"], "hold")

    def test_06_new_recorded_green_releases(self):
        s = retry_state("Tuber"); s["context"]["green"] = "t9999u"
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "proceed"); m.assert_called()

    def test_07_window_expiry_releases(self):
        self.now = T1876 + timedelta(hours=25)
        _, body, _ = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "proceed")

    def test_08_non_retry_action_unaffected(self):
        s = retry_state("Tuber"); s["action"] = "publish"
        _, body, _ = self.call(s)
        self.assertEqual(body["choice"], "proceed")

    def test_09_missing_file_retry_holds_under_enforce(self):
        # R2 M2: a missing decisions.jsonl fails closed for retry-class calls when enforce is on.
        self.dec.unlink(missing_ok=True)
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history_missing")
        m.assert_not_called()

    def test_09b_empty_file_is_readable_first_run(self):
        # An existing empty log is a first-run file, not a missing one, so a retry proceeds.
        self.dec.write_text("")
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "proceed"); m.assert_called()

    def test_10_malformed_lines_skipped_and_hold_kept(self):
        self.dec.write_text("not json\n" + FIX.read_text().splitlines()[0] + "\n{broken\n")
        _, body, _ = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold")

    def test_11_prior_error_marks_retry_and_matches_on_green(self):
        # prior_error makes this retry-class even when the action is launch_bot.
        # Matching is on green id alone, so the L1876 hold still applies.
        s = retry_state("Tuber"); s["action"] = "launch_bot"; s["context"]["prior_error"] = "timeout"
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "hold"); m.assert_not_called()
        s["context"]["green"] = "t9999u"
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "proceed"); m.assert_called()

    def test_12_log_only_mode_records_hold_but_acts_old(self):
        self.cfg["gate"] = "log_only"
        _, body, _ = self.call(retry_state("Tuber"))
        self.assertEqual(body["jev_choice"], "hold"); self.assertEqual(body["choice"], "proceed")

    def test_13_gate_row_has_no_cost(self):
        self.call(retry_state("Tuber"))
        r = self.decisions()[-1]
        self.assertEqual(r["cost_reason"], "no_jev_call"); self.assertEqual(r["committed_cents"], 0)


class Helpers(unittest.TestCase):
    def test_ts_formats(self):
        self.assertIsNotNone(history._parse_ts("2026-10-12T12:18:12-0400"))
        self.assertIsNotNone(history._parse_ts("2026-11-28T13:16:38.470585+00:00"))
        self.assertIsNone(history._parse_ts("bad"))

    def test_missing_file_is_no_history(self):
        # R2 M2: a missing file raises HistoryMissing (fail closed at the gate, not empty history).
        with self.assertRaises(history.HistoryMissing):
            history.prior_stop_holds(Path("/nonexistent/x.jsonl"), ("retry", "g"))

    def test_key_ignores_caller(self):
        self.assertEqual(history.retry_key(ROWS[0]), history.retry_key(ROWS[1]))


class CallerErrors(Base):
    def test_bad_input_classes(self):
        c = hints.classify_bad_input
        self.assertEqual(c("")[0], "empty_input")
        self.assertEqual(c("hello")[0], "not_object")
        self.assertEqual(c("{caller: engineer, goal: x}")[0], "unquoted_keys")
        self.assertEqual(c("{'caller': 'x'}")[0], "single_quotes")
        self.assertEqual(c('{"a": 1,}')[0], "trailing_comma")
        self.assertEqual(c('{"a": "it')[0], "unbalanced_braces")

    def test_bad_input_cli_payload_and_row(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["{caller: engineer, goal: x}"])
        body = json.loads(out.getvalue())
        self.assertEqual(rc, 2); self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["hint_code"], "unquoted_keys"); self.assertIn("example", body)
        self.assertIn("Hint [unquoted_keys]", err.getvalue())
        r = self.decisions()[-1]
        self.assertEqual((r["error"], r["hint_code"]), ("bad_input", "unquoted_keys"))
        self.assertNotIn("engineer", json.dumps(r))  # input content is never logged

    def test_goal_required_names_seen_fields_and_alias(self):
        rc, out, err = self.run_cli({"caller": "Loop", "action": "publish", "task": "do a thing"})
        body = json.loads(out)
        self.assertEqual(rc, 2); self.assertEqual(body["error"], "goal_required")
        self.assertIn("Fields seen: action, caller, task", err)
        self.assertTrue(any("'task'" in h for h in body["hints"]))
        self.assertEqual(body["choice"], "hold")  # still fails closed, no alias accepted
        self.assertIn("example", body)
        self.assertTrue(self.decisions()[-1]["hints"])

    def test_green_id_field_hint_and_still_no_green(self):
        st = {"decision_type": "needs_approval", "caller": "Engineer", "action": "file_edit",
              "goal": "edit sandbox", "green_id": "t1u"}
        with mock.patch.object(router, "system_one", return_value=_fake_result("coding", 0.9)):
            rc, out, err = self.run_cli(st)
        body = json.loads(out)
        self.assertEqual(body["choice"], "ask_chris")  # no alias: green_id does not count
        self.assertTrue(any("named 'green'" in h for h in body["hints"]))
        self.assertIn("hint:", err)

    def test_clean_state_has_no_hints(self):
        self.assertEqual(hints.schema_hints({"caller": "x", "action": "a", "goal": "g", "green": "t1u"}), [])


if __name__ == "__main__":
    unittest.main()



class VetP2Fixes(_ReplayHarness):
    """Vet P2 WARN items (2026-12-03 afternoon ET). Each finding has a test.

    Inherits Replay.setUp/call only for fixtures; test_01..test_13 live on Replay, not here,
    because this class overrides none of those names except through inheritance. To avoid
    running them twice, methods below are uniquely numbered from 14.
    """

    def test_14_renamed_action_rebuild_holds(self):
        s = retry_state("Tuber"); s["action"] = "rebuild"
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history")
        m.assert_not_called()

    def test_15_renamed_action_retry_build_holds(self):
        s = retry_state("Tuber"); s["action"] = "retry_build"
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "hold"); m.assert_not_called()

    def test_16_missing_action_same_green_holds(self):
        s = retry_state("Tuber"); s["action"] = ""; s["context"].pop("action", None)
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "hold"); m.assert_not_called()

    def test_17_publish_same_green_still_proceeds(self):
        s = retry_state("Tuber"); s["action"] = "publish"
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "proceed"); m.assert_called()

    def test_18_unreadable_decisions_holds(self):
        # Keep the decisions file writable so the result row can be logged. The history
        # read itself fails closed.
        with mock.patch.object(history, "prior_stop_holds", side_effect=history.HistoryUnreadable("denied")):
            _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history_unreadable")
        m.assert_not_called()
        self.assertEqual(self.decisions()[-1]["reason"], "stop_retry_history_unreadable")

    def test_19_prior_stop_holds_raises_on_unreadable_path(self):
        d = Path(self.tmp.name) / "not-a-log"
        d.mkdir()
        with self.assertRaises(history.HistoryUnreadable):
            history.prior_stop_holds(d, ("retry", GREEN), self.now)
        f = Path(self.tmp.name) / "blocked.jsonl"
        f.write_text("{}" + "\n")
        # r3 (Vet R2-M1): history now reads through os.open (safe, non-blocking)
        with mock.patch("os.open", side_effect=PermissionError("denied")):
            with self.assertRaises(history.HistoryUnreadable):
                history.prior_stop_holds(f, ("retry", GREEN), self.now)


    def test_20_missing_file_holds_retry_but_not_publish(self):
        self.dec.unlink(missing_ok=True)
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history_missing")
        m.assert_not_called()
        # Non-retry first-run (publish) is unaffected.
        s = retry_state("Tuber"); s["action"] = "publish"
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "proceed"); m.assert_called()

    def test_21_max_retries_zero_does_not_hold_non_retry(self):
        self.cfg["limits"] = {"max_retries_same_error": 0}
        s = retry_state("Tuber"); s["action"] = "render"
        _, body, m = self.call(s)
        self.assertEqual(body["choice"], "proceed"); m.assert_called()

    def test_22_max_retries_zero_treated_as_one_on_retry(self):
        # 0 is invalid, falls back to 1: a retry with one prior hold still holds.
        self.cfg["limits"] = {"max_retries_same_error": 0}
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold"); m.assert_not_called()

    def test_23_max_retries_negative_treated_as_one(self):
        self.cfg["limits"] = {"max_retries_same_error": -3}
        s = retry_state("Tuber"); s["action"] = "publish"
        _, body, _ = self.call(s)
        self.assertEqual(body["choice"], "proceed")
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold"); m.assert_not_called()

    def test_24_green_id_case_and_spaces_still_hold(self):
        # History row uses the canonical casing; the caller uses upper case and padding.
        # Removing .lower() or .strip() in fold_green must fail this test.
        for g in (GREEN.upper(), "  " + GREEN + "  ", GREEN[:10].upper() + GREEN[10:],
                  GREEN.swapcase()):
            s = retry_state("Tuber"); s["context"]["green"] = g
            _, body, m = self.call(s)
            self.assertEqual(body["choice"], "hold", g); m.assert_not_called()

    def test_25_future_dated_row_is_ignored(self):
        # Intended: a hold dated after now does not count (not happened yet; would otherwise
        # let a far-future ts hold a green until that date plus the window).
        future = (self.now + timedelta(hours=1)).isoformat()
        far = (self.now + timedelta(days=365)).isoformat()
        past = ROWS[0]  # L1876, in window
        base = {k: past[k] for k in past}
        rows = []
        for ts in (future, far):
            r = dict(base); r["ts"] = ts
            rows.append(json.dumps(r))
        self.dec.write_text("\n".join(rows) + "\n")
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "proceed", "future-dated holds must be ignored")
        m.assert_called()
        # Control: the same row with a past ts still holds.
        self.dec.write_text(json.dumps(dict(base)) + "\n")
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold"); m.assert_not_called()


class ThresholdHelper(unittest.TestCase):
    def test_hold_threshold_guard(self):
        import warnings
        warnings.simplefilter("ignore", history.JevConfigWarning)
        self.assertEqual(history.hold_threshold(0), 1)
        self.assertEqual(history.hold_threshold(-1), 1)
        self.assertEqual(history.hold_threshold("0"), 1)
        self.assertEqual(history.hold_threshold(None), 1)
        self.assertEqual(history.hold_threshold("nope"), 1)
        self.assertEqual(history.hold_threshold(2), 2)
        self.assertEqual(history.hold_threshold(1), 1)

    def test_is_retry_action_family(self):
        # After R2, this is "not an unambiguous terminal" (publish/schedule).
        self.assertTrue(history.is_retry_action(""))
        self.assertTrue(history.is_retry_action(None))
        self.assertTrue(history.is_retry_action("rebuild"))
        self.assertTrue(history.is_retry_action("research"))
        self.assertTrue(history.is_retry_action("render"))  # render needs history to be first
        self.assertFalse(history.is_retry_action("publish"))
        self.assertFalse(history.is_retry_action("schedule"))
        self.assertFalse(history.is_retry_action("PUBLISH"))
        self.assertFalse(history.is_retry_action("  pub-lish  "))

    def test_hold_threshold_emits_warning(self):
        import warnings
        with warnings.catch_warnings(record=True) as rec:
            warnings.simplefilter("always")
            history.hold_threshold(0)
            history.hold_threshold(-3)
            history.hold_threshold("nope")
        codes = [w.category for w in rec]
        self.assertTrue(any(c is history.JevConfigWarning for c in codes))
        self.assertGreaterEqual(len(rec), 3)
        with warnings.catch_warnings(record=True) as rec:
            warnings.simplefilter("always")
            history.hold_threshold(1)
        self.assertEqual(rec, [])

    def test_config_sanity_flags(self):
        self.assertEqual(history.config_sanity({"limits": {}}), [])
        self.assertEqual(history.config_sanity({"limits": {"max_retries_same_error": 1, "stop_retry_window_hours": 24}}), [])
        flags = {f["code"] for f in history.config_sanity({"limits": {"max_retries_same_error": 0}})}
        self.assertIn("max_retries_coerced", flags)
        flags = {f["code"] for f in history.config_sanity({"limits": {"max_retries_same_error": 11}})}
        self.assertIn("max_retries_above_cap", flags)
        flags = {f["code"] for f in history.config_sanity({"limits": {"stop_retry_window_hours": 0}})}
        self.assertIn("window_disables_hold", flags)
        flags = {f["code"] for f in history.config_sanity({"limits": {"stop_retry_window_hours": -1}})}
        self.assertIn("window_disables_hold", flags)
        flags = {f["code"] for f in history.config_sanity({"limits": {"stop_retry_window_hours": "abc"}})}
        self.assertIn("window_invalid", flags)
        flags = {f["code"] for f in history.config_sanity({"limits": {"max_retries_same_error": "x"}})}
        self.assertIn("max_retries_invalid", flags)

    def test_normalize_action(self):
        n = history.normalize_action
        self.assertEqual(n("PUBLISH"), "publish")
        self.assertEqual(n("  pub-lish  "), "publish")
        self.assertEqual(n("re-try"), "retry")
        self.assertEqual(n("try again"), "tryagain")
        self.assertEqual(n("re\u200btry"), "retry")
        self.assertEqual(n("r\u0435try"), "retry")  # Cyrillic e
        self.assertEqual(n("retr\u0443"), "retry")  # Cyrillic y


class VetP2R2(_ReplayHarness):
    """Vet P2 R2 items (M1 allowlist+normalize, M2 missing file, L2 prior-row fold and empty green)."""

    def _hold(self, action, green=None):
        s = retry_state("Tuber")
        s["action"] = action
        if green is not None:
            s["context"]["green"] = green
        return self.call(s)

    def test_26_synonyms_and_spacing_hold(self):
        for act in ("re-try", "redo", "build_again", "try again", "regenerate", "resubmit", "rerun_render"):
            _, body, m = self._hold(act)
            self.assertEqual(body["choice"], "hold", act)
            self.assertEqual(body["gate_reason"], "stop_retry_history", act)
            m.assert_not_called()

    def test_27_zero_width_inside_retry_holds(self):
        act = "re\u200btry"
        _, body, m = self._hold(act)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history")
        m.assert_not_called()
        # Also a zero-width prefix, as in Vet's probe.
        _, body, m = self._hold("\u200bretry")
        self.assertEqual(body["choice"], "hold")
        m.assert_not_called()

    def test_28_cyrillic_lookalike_holds(self):
        # Cyrillic e (U+0435) and y (U+0443) in "retry".
        for act in ("r\u0435try", "retr\u0443", "r\u0435tr\u0443"):
            _, body, m = self._hold(act)
            self.assertEqual(body["choice"], "hold", ascii(act))
            self.assertEqual(body["gate_reason"], "stop_retry_history", ascii(act))
            m.assert_not_called()

    def test_29_terminal_publish_and_schedule_and_first_render_proceed(self):
        for act in ("publish", "schedule", "render", "PUBLISH", "  sche-dule  "):
            _, body, m = self._hold(act)
            self.assertEqual(body["choice"], "proceed", act)
            m.assert_called()

    def test_30_new_green_still_proceeds(self):
        _, body, m = self._hold("re-try", green="t9999u")
        self.assertEqual(body["choice"], "proceed")
        m.assert_called()

    def test_31_second_render_after_render_hold_is_held(self):
        row = dict(ROWS[0])
        row["action"] = "render"
        row["green"] = GREEN
        self.dec.write_text(json.dumps(row) + "\n")
        _, body, m = self._hold("render")
        self.assertEqual(body["choice"], "hold")
        m.assert_not_called()
        _, body, m = self._hold("publish")
        self.assertEqual(body["choice"], "proceed")
        m.assert_called()

    def test_32_prior_row_uppercase_or_padded_green_holds(self):
        for stored in (GREEN.upper(), "  " + GREEN + "  ", GREEN.swapcase()):
            row = dict(ROWS[0])
            row["green"] = stored
            row.pop("green_id", None)
            self.dec.write_text(json.dumps(row) + "\n")
            s = retry_state("Tuber")
            s["context"]["green"] = GREEN.lower()
            _, body, m = self.call(s)
            self.assertEqual(body["choice"], "hold", repr(stored))
            m.assert_not_called()

    def test_33_empty_or_whitespace_green_never_matches(self):
        for g in ("", "   ", "\t"):
            s = retry_state("Tuber")
            s["context"]["green"] = g
            s["green"] = g
            _, body, m = self.call(s)
            self.assertNotEqual(body.get("gate_reason"), "stop_retry_history", repr(g))
            if body["choice"] == "hold":
                self.assertNotEqual(body.get("gate_reason"), "stop_retry_history")
        for stored in ("", "   "):
            row = dict(ROWS[0])
            row["green"] = stored
            row["green_id"] = stored
            self.dec.write_text(json.dumps(row) + "\n")
            s = retry_state("Tuber")
            s["context"]["green"] = ""
            s["green"] = ""
            _, body, m = self.call(s)
            self.assertNotEqual(body.get("gate_reason"), "stop_retry_history", repr(stored))

    def test_34_missing_file_does_not_treat_render_as_first(self):
        self.dec.unlink(missing_ok=True)
        _, body, m = self._hold("render")
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history_missing")
        m.assert_not_called()


    def test_35_second_retry_after_missing_log_hold_still_holds(self):
        # The first missing-log hold writes a row (recreating the file). That row
        # must count as a prior hold so the next retry on the same green still holds.
        self.dec.unlink(missing_ok=True)
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history_missing")
        m.assert_not_called()
        self.assertTrue(self.dec.is_file())
        rows = self.decisions()
        self.assertTrue(rows)
        self.assertEqual(rows[-1]["reason"], "stop_retry_history_missing")
        _, body, m = self.call(retry_state("Tuber"))
        self.assertEqual(body["choice"], "hold")
        self.assertIn(body["gate_reason"], ("stop_retry_history", "stop_retry_history_missing"))
        m.assert_not_called()

    def test_36_fullwidth_publish_proceeds(self):
        # N1: NFKC must turn fullwidth publish into the terminal allowlist item.
        # Dropping NFKC would fail closed (hold) and this test would fail.
        act = "ｐｕｂｌｉｓｈ"
        self.assertEqual(history.normalize_action(act), "publish")
        _, body, m = self._hold(act)
        self.assertEqual(body["choice"], "proceed")
        m.assert_called()

    def test_37_publish_plus_combining_mark_holds(self):
        # N5: leftover non-ASCII after normalisation is not treated as terminal.
        # "publish" plus a combining acute must hold. Dropping the leftover-non-ASCII
        # guard would let this through as publish.
        act = "publish́"
        self.assertNotEqual(history.normalize_action(act), "publish")
        self.assertTrue(history.has_leftover_non_ascii(history.normalize_action(act)))
        _, body, m = self._hold(act)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "stop_retry_history")
        m.assert_not_called()
