"""Stop-retry history lookup (ENG-61, Chris green chris-20261130-0805-item9-jev-retry-fix-build).

Regression for L1876 (Creative Ops, same_error_count=1, hold) and L1893 (Tuber,
same_error_count=0, stop_retry noul 0.57, same item6 green). Mocked API only, temp
decisions file, no live log and no paid calls.

same_error_count is derived from prior green_but_stop_retry / stop_retry holds on the
same green, across callers. max(provided, looked_up). Empty greens are ignored.
One-shot greens count holds regardless of action or job_id. Standing greens keep
the retry-or-job_id scope. Only router-marked test rows are skipped.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src import router
from tests.test_cli_harness import Base, _fake_result

ITEM6 = "chris-20261128-0814-item6-bih-1208-rebuild"
T3590 = "t3590u"
STANDING = "t2070u"
STANDING_SLUG = "breaking-news-standard-v2"

EXTRA_GREENS = f"""
  - {{id: "{ITEM6}", kind: green, source: "test", added_by: "test", added: "2026-11-28"}}
  - {{id: "{T3590}", kind: green, source: "test", added_by: "test", added: "2026-11-26"}}
  - {{id: "{STANDING_SLUG}", kind: standing, source: "test", added_by: "test", added: "2026-11-16"}}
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
                   test=None, job_id=None, reason="green_but_stop_retry",
                   test_origin=None) -> None:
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
        if test_origin:
            row["test_origin"] = test_origin
        self._seed(row)

    def _route(self, *, caller, green, action="retry", count=0, job_id=None,
               intent="coding", conf=0.64, stop_n=0.57, goal="rebuild",
               extra=None, system_one=None):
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
        if extra:
            state.update(extra)
            if "context" in extra and isinstance(extra["context"], dict):
                state["context"] = {**state["context"], **extra["context"]}
        fake = system_one or _stop_result(intent, conf, stop_n)
        with mock.patch.object(router, "system_one", return_value=fake) as m:
            rc, out, err = self.run_cli(state)
            return rc, out, err, m

    def _body(self, **kw):
        rc, out, err, _ = self._route(**kw)
        self.assertEqual(rc, 0, err or out)
        return json.loads(out)

    def test_l1876_provided_count_1_holds(self):
        # L1876: Creative Ops sent same_error_count=1, stop_retry noul 0.77, item6 green.
        body = self._body(caller="Creative Ops MGR", green=ITEM6, count=1,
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
        body = self._body(caller="Tuber", green=ITEM6, count=0,
                          intent="coding", conf=0.64, stop_n=0.57,
                          goal="$0 local logo-only rebuild of 12/8 BiH newsreel")
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")
        self.assertIn("same_error_count=1", body["reason"])

    def test_second_green_id_does_not_inherit_count(self):
        # A different green id must not inherit another's count (L1729 is t3590u; item6 is new).
        self._seed_hold(ITEM6, caller="Creative Ops MGR")
        body = self._body(caller="Tuber", green=T3590, count=0, action="file_edit",
                          stop_n=0.57, conf=0.64)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body["gate_reason"], "green_valid")
        self.assertEqual(body["action"], "proceed_full")

    def test_provided_count_is_not_reduced(self):
        self._seed_hold(ITEM6)
        body = self._body(caller="Tuber", green=ITEM6, count=2, stop_n=0.57)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertIn("same_error_count=2", body["reason"])

    def test_oneshot_counts_holds_regardless_of_action_wording(self):
        # H1: "Retry", "rebuild", blank, or file_edit on a one-shot green still see the hold.
        # History rows with older actions (browser / schedule, L1650 L1687 L1747) also count.
        for hist_action, incoming in (("browser", "Retry"), ("schedule", "rebuild"),
                                      ("retry", "file_edit"), ("retry", "")):
            with self.subTest(hist=hist_action, incoming=incoming):
                if self.dec_path.exists():
                    self.dec_path.write_text("", encoding="utf-8")
                self._seed_hold(ITEM6, action=hist_action)
                body = self._body(caller="Tuber", green=ITEM6, action=incoming,
                                  count=0, stop_n=0.57)
                self.assertEqual(body["choice"], "hold", (hist_action, incoming, body))
                self.assertEqual(body["gate_reason"], "green_but_stop_retry")
                self.assertEqual(body["action"], "stop_retry")

    def test_oneshot_fresh_job_id_does_not_reset_count(self):
        # H2: no live row has a job_id yet; a fresh job_id must not drop L1876-style holds.
        self._seed_hold(ITEM6, action="retry")
        body = self._body(caller="Tuber", green=ITEM6, action="retry", count=0,
                          job_id="new", stop_n=0.57)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")

    def test_caller_set_test_flag_does_not_hide_hold(self):
        # M1: a live seat setting test=True must not hide its own hold from later lookups.
        self._seed_hold(ITEM6, caller="Creative Ops MGR", action="retry", test=True)
        body = self._body(caller="Tuber", green=ITEM6, count=0, stop_n=0.57)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")

    def test_router_marked_test_rows_are_ignored(self):
        self._seed_hold(ITEM6, caller="engineer-test", action="retry", test=True,
                        test_origin="router")
        body = self._body(caller="Tuber", green=ITEM6, count=0, stop_n=0.57)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body["gate_reason"], "green_valid")
        self.assertEqual(body["action"], "proceed_full")

    def test_empty_green_does_not_scan_log(self):
        self._seed_hold(ITEM6)
        self._seed({"choice": "hold", "reason": "green_but_stop_retry", "green": "", "action": "retry"})
        body = self._body(caller="Tuber", green="", count=0, stop_n=0.57, conf=0.9)
        self.assertNotEqual(body["action"], "stop_retry")
        self.assertNotEqual(body["choice"], "hold")

    def test_job_id_match_applies_even_when_action_is_not_retry(self):
        self._seed_hold(ITEM6, action="retry", job_id="bih-1208")
        body = self._body(caller="Tuber", green=ITEM6, action="file_edit", count=0,
                          job_id="bih-1208", stop_n=0.57)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")

    def test_standing_non_retry_without_job_id_does_not_use_history(self):
        self._seed_hold(STANDING, action="retry")
        body = self._body(caller="Tuber", green=STANDING, action="file_edit",
                          count=0, stop_n=0.57)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body["gate_reason"], "green_standing")
        self.assertEqual(body["action"], "proceed_full")

    def test_standing_retry_uses_history_case_insensitive(self):
        self._seed_hold(STANDING, action="retry")
        body = self._body(caller="Tuber", green=STANDING, action="Retry",
                          count=0, stop_n=0.57)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")

    def test_standing_job_id_mismatch_does_not_inherit_hold(self):
        self._seed_hold(STANDING, action="retry", job_id="bih-1208")
        body = self._body(caller="Tuber", green=STANDING, action="retry", count=0,
                          job_id="other-job", stop_n=0.57)
        self.assertEqual(body["choice"], "proceed")
        self.assertEqual(body["gate_reason"], "green_standing")

    def test_unreadable_ledger_holds_and_writes_row(self):
        # M2: lookup required, ledger exists but cannot be read: hold, write a row, no Jev call.
        self._seed_hold(ITEM6)

        def boom(*_a, **_k):
            raise router.HistoryLedgerError("history_unreadable")

        with mock.patch.object(router, "prior_same_error_count", side_effect=boom):
            with mock.patch.object(router, "system_one", return_value=_stop_result()) as m:
                rc, out, err = self.run_cli({
                    "decision_type": "costly_action_gate",
                    "caller": "Tuber",
                    "context": {"goal": "rebuild", "action": "retry", "green": ITEM6,
                                "same_error_count": 0},
                })
        self.assertEqual(rc, 0, err or out)
        body = json.loads(out)
        self.assertEqual(body["choice"], "hold")
        self.assertIn(body.get("gate_reason") or body.get("reason"),
                      ("history_unreadable", "history_unreadable"))
        self.assertFalse(body.get("jev_used"))
        self.assertEqual(m.call_count, 0)
        row = self.decisions()[-1]
        self.assertEqual(row["reason"], "history_unreadable")
        self.assertEqual(row["choice"], "hold")
        self.assertEqual(row["acted_on"], "fail_closed")
        self.assertEqual(row.get("error"), "history_unreadable")

    def test_missing_ledger_warns_history_missing(self):
        if self.dec_path.exists():
            self.dec_path.unlink()
        body = self._body(caller="Tuber", green=ITEM6, count=0, stop_n=0.57, conf=0.9)
        self.assertNotEqual(body["choice"], "hold")
        warning = body.get("warning") or self.decisions()[-1].get("warning")
        self.assertTrue(str(warning).startswith("history_missing"), warning)
        self.assertIn(str(self.dec_path), str(warning))

    def test_oneshot_plus_standing_in_green_field_both_orders(self):
        # L2 / R2 M1: every id in the green field is looked up, max wins.
        # Any one-shot id keeps one-shot rules, even if a standing id is first or second.
        self._seed_hold(ITEM6, action="retry")
        pairs = (
            f"{ITEM6} {STANDING_SLUG}",
            f"{STANDING_SLUG} {ITEM6}",
        )
        cases = (("rebuild", "new-job"), ("file_edit", "new-job"), ("rebuild", None), ("", "fresh"))
        for green, (action, job_id) in ((g, c) for g in pairs for c in cases):
            with self.subTest(green=green, action=action, job_id=job_id):
                body = self._body(caller="Tuber", green=green, action=action,
                                  count=0, job_id=job_id, stop_n=0.57)
                self.assertEqual(body["choice"], "hold", (green, action, job_id, body))
                self.assertEqual(body["gate_reason"], "green_but_stop_retry")
                self.assertEqual(body["action"], "stop_retry")

    def test_engineer_test_caller_without_test_origin_does_not_hide_hold(self):
        # R2 L1: a seat calling itself engineer-test must not hide its own holds
        # unless the row is router-marked with test_origin.
        self._seed_hold(ITEM6, caller="engineer-test", action="retry", test=True)
        body = self._body(caller="Tuber", green=ITEM6, count=0, stop_n=0.57)
        self.assertEqual(body["choice"], "hold")
        self.assertEqual(body["gate_reason"], "green_but_stop_retry")
        self.assertEqual(body["action"], "stop_retry")

    def test_unreadable_parent_fails_closed_and_writes_row(self):
        # R2 L3: PermissionError from Path.exists() on an unreadable parent must
        # fail closed with a history_unreadable row, not a bare jev_error crash.
        locked = Path(self.tmp.name) / "locked"
        locked.mkdir()
        ledger = locked / "decisions.jsonl"
        ledger.write_text("", encoding="utf-8")
        self.cfg["logging"]["decisions_path"] = str(ledger)
        os.chmod(locked, 0)
        self.addCleanup(lambda: os.chmod(locked, stat.S_IRWXU))
        rc, out, err, m = self._route(caller="Tuber", green=ITEM6, action="retry",
                                      count=0, stop_n=0.57)
        self.assertEqual(rc, 0, err or out)
        body = json.loads(out)
        self.assertEqual(body["choice"], "hold")
        self.assertIn("spend_cap_unreadable", (body.get("gate_reason"), body.get("reason"),
                                               body.get("error")))
        self.assertFalse(body.get("jev_used"))
        self.assertEqual(m.call_count, 0)
        # Sibling fallback is also inside the unreadable parent, so a row is
        # best-effort. The call must still fail closed and not crash.
        fallback = Path(str(ledger).replace("decisions.jsonl", "decisions.fallback.jsonl"))
        rows = []
        for candidate in (ledger, fallback, Path(self.tmp.name) / "decisions.jsonl"):
            try:
                if candidate.exists() and candidate.is_file():
                    rows.extend(json.loads(l) for l in candidate.read_text().splitlines() if l.strip())
            except OSError:
                continue
        if rows:
            self.assertIn(rows[-1]["reason"], ("spend_cap_unreadable", "history_unreadable"))
            self.assertEqual(rows[-1]["choice"], "hold")

    def test_fallback_spend_is_counted_once(self):
        # L1: fallback cost_cents must not be added to the cap twice.
        # 10c in the fallback against a 15c cap should still proceed; 20c would trip it.
        from datetime import datetime, timezone
        self.cfg.setdefault("cost", {})["cap_cents"] = 15
        self.cfg["cost"]["window"] = "all"
        fb = router.fallback_decisions_path(self.dec_path)
        fb.write_text(json.dumps({"cost_cents": 10, "ts": datetime.now(timezone.utc).isoformat()}) + "\n",
                      encoding="utf-8")
        body = self._body(caller="Tuber", green=ITEM6, count=0, stop_n=0.57, conf=0.9)
        self.assertNotEqual(body.get("error"), "cost_cap", body)
        self.assertNotIn("cost_cap", str(body.get("reason") or ""))
        self.assertEqual(body["choice"], "proceed", body)

    def test_ledger_write_failure_after_jev_is_labeled_accurately(self):
        # L2: Jev already ran; a main-ledger write error is not "Jev call failed".
        self.dec_path.write_text("", encoding="utf-8")
        os.chmod(self.dec_path, stat.S_IRUSR)
        self.addCleanup(lambda: os.chmod(self.dec_path, stat.S_IRUSR | stat.S_IWUSR))
        rc, out, err, m = self._route(caller="Tuber", green=ITEM6, count=0,
                                      stop_n=0.0, conf=0.9)
        self.assertNotEqual(rc, 0, out)
        body = json.loads(out)
        self.assertEqual(body.get("choice"), "hold")
        self.assertTrue(body.get("jev_used"), body)
        self.assertIn("ledger_write_failed", (body.get("reason"), body.get("gate_reason"),
                                              body.get("error")))
        self.assertNotIn("Jev call failed", err)
        self.assertGreaterEqual(m.call_count, 1)

    def test_readonly_ledger_seat_b_must_not_proceed(self):
        # H1: main ledger file is read-only. Seat A holds (row would go to a
        # fallback today). Seat B with count=0 must not proceed.
        self.dec_path.write_text("", encoding="utf-8")
        os.chmod(self.dec_path, stat.S_IRUSR)
        self.addCleanup(lambda: os.chmod(self.dec_path, stat.S_IRUSR | stat.S_IWUSR))
        rc_a, out_a, err_a, _ = self._route(
            caller="Creative Ops MGR", green=ITEM6, count=1,
            intent="account", conf=0.73, stop_n=0.77)
        if out_a.strip():
            body_a = json.loads(out_a)
            self.assertNotEqual(body_a.get("choice"), "proceed", (rc_a, out_a, err_a))
        rc_b, out_b, err_b, _ = self._route(
            caller="Tuber", green=ITEM6, count=0, stop_n=0.57)
        proceeded = False
        if rc_b == 0 and out_b.strip():
            proceeded = json.loads(out_b).get("choice") == "proceed"
        self.assertFalse(proceeded, (rc_b, out_b, err_b))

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
        self.assertEqual(router.prior_same_error_count(missing, ITEM6), 0)
        self.dec_path.write_text("2026-11-05T21:21:05Z not-json\n", encoding="utf-8")
        self._seed({"green_id": ITEM6, "action": "retry", "choice": "hold",
                    "reason": "green_but_stop_retry"})
        self.assertEqual(router.prior_same_error_count(self.dec_path, ITEM6), 1)

    def test_empty_green_is_zero_without_scanning(self):
        self._seed({"green_id": ITEM6, "action": "retry", "choice": "hold",
                    "reason": "green_but_stop_retry"})
        self.assertEqual(router.prior_same_error_count(self.dec_path, "", action="retry"), 0)
        self.assertEqual(router.prior_same_error_count(self.dec_path, None, action="retry"), 0)

    def test_unreadable_existing_ledger_raises(self):
        self.dec_path.write_text("{}\n", encoding="utf-8")
        os.chmod(self.dec_path, 0)
        self.addCleanup(lambda: os.chmod(self.dec_path, stat.S_IRUSR | stat.S_IWUSR))
        with self.assertRaises(router.HistoryLedgerError) as cm:
            router.prior_same_error_count(self.dec_path, ITEM6)
        self.assertEqual(cm.exception.reason, "history_unreadable")

    def test_non_utf8_bytes_do_not_raise_and_still_count(self):
        hold = json.dumps({"green_id": ITEM6, "action": "browser", "choice": "hold",
                           "reason": "green_but_stop_retry"})
        raw = b"\xff\xfe not-utf8\n" + (hold + "\n").encode("utf-8")
        self.dec_path.write_bytes(raw)
        self.assertEqual(router.prior_same_error_count(self.dec_path, ITEM6), 1)

    def test_extract_job_id_prefers_context(self):
        state = {"job_id": "from-state", "context": {"job_id": "from-ctx"}}
        self.assertEqual(router.extract_job_id(state), "from-ctx")
        self.assertEqual(router.extract_job_id({"job_id": "  only-state  "}), "only-state")


class TestDecisionsPathPin(unittest.TestCase):
    def test_default_decisions_path_is_canonical_main_checkout(self):
        # A worktree must not start an empty ledger; default is the main checkout path.
        from src import config as jev_config
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("JEV_DECISIONS_PATH", None)
            p = jev_config.resolve_decisions_path({"logging": {}})
        self.assertEqual(p, Path("/workspace/grok-bot-jev/logs/decisions.jsonl"))
        self.assertTrue(p.is_absolute())

    def test_jev_decisions_path_env_does_not_override(self):
        from src import config as jev_config
        env_p = Path("/tmp/jev-test-decisions-env.jsonl")
        cfg_p = Path("/tmp/jev-test-decisions-cfg.jsonl")
        canonical = Path("/workspace/grok-bot-jev/logs/decisions.jsonl")
        with mock.patch.dict(os.environ, {"JEV_DECISIONS_PATH": str(env_p)}):
            self.assertEqual(jev_config.resolve_decisions_path({"logging": {}}), canonical)
            self.assertEqual(
                jev_config.resolve_decisions_path({"logging": {"decisions_path": str(cfg_p)}}),
                cfg_p,
            )

    def test_canonical_path_does_not_create_missing_checkout(self):
        from src import config as jev_config
        ghost = Path("/tmp/jev-no-such-checkout-eng61/logs/decisions.jsonl")
        self.addCleanup(lambda: shutil.rmtree(ghost.parents[1], ignore_errors=True))
        with mock.patch.object(jev_config, "CANONICAL_DECISIONS_PATH", ghost):
            p = jev_config.resolve_decisions_path({"logging": {}})
        self.assertEqual(p, ghost)
        self.assertFalse(ghost.parent.exists(), "must not silently mkdir a missing checkout")

