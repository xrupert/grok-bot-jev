"""ENG-177 round 4 tests (Vet VET-r3 R1): non-regular decisions path and scan_tail_bytes clamp. Staged only."""
from __future__ import annotations

import json
import os
import signal
import stat
from pathlib import Path
from unittest import mock

from src import router
from tests.test_budget_check_20261211 import BudgetBase
from tests.test_jevfix2_20261116 import cg


class _Timeout(Exception):
    pass


def _alarm(signum, frame):
    raise _Timeout("read blocked")


class TestR1NonRegular(BudgetBase):
    def _key_row(self):
        s = cg(goal="r1 scan", green="t1s2")
        self.go(s)
        return self.last()

    def _timed(self, fn, *a):
        old = signal.signal(signal.SIGALRM, _alarm)
        signal.alarm(5)
        try:
            return fn(*a)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def test_fifo_at_decisions_path_is_refused_without_blocking(self):
        row = self._key_row()
        fifo = Path(self.tmp.name) / "dec-fifo.jsonl"
        os.mkfifo(fifo)
        self.assertTrue(stat.S_ISFIFO(os.stat(fifo).st_mode))
        got = self._timed(router._budget_repeat_prior_task, row["budget_task_key"], {"caller": row.get("caller")}, fifo, {})
        self.assertEqual(got, (0, "not_regular_file"))

    def test_device_at_decisions_path_is_refused(self):
        row = self._key_row()
        got = self._timed(router._budget_repeat_prior_task, row["budget_task_key"], {"caller": row.get("caller")}, Path("/dev/null"), {})
        self.assertEqual(got, (0, "not_regular_file"))

    def test_directory_at_decisions_path_is_refused(self):
        row = self._key_row()
        d = Path(self.tmp.name) / "dec-dir"
        d.mkdir()
        got = self._timed(router._budget_repeat_prior_task, row["budget_task_key"], {"caller": row.get("caller")}, d, {})
        pass
        self.assertEqual(got, (0, "not_regular_file"))

    def test_flag_is_logged_on_the_row_and_call_proceeds(self):
        s = cg(goal="r1 flag", green="t1s2")
        with mock.patch.object(router, "_budget_repeat_prior_task", return_value=(0, "not_regular_file")):
            out = self.go(s)
        row = self.last()
        self.assertEqual(row.get("budget_scan_flag"), "not_regular_file")
        self.assertEqual(row.get("budget_repeat_prior"), 0)

    def test_regular_file_has_no_flag(self):
        s = cg(goal="r1 regular", green="t1s2")
        self.go(s)
        self.assertNotIn("budget_scan_flag", self.last())


class TestR1Clamp(BudgetBase):
    def _seen(self, value):
        seen = {}
        real = router._budget_tail_lines

        def spy(path, max_bytes):
            seen["n"] = max_bytes
            return real(path, max_bytes)

        s = cg(goal="r1 clamp", green="t1s2")
        if value is not None:
            self.cfg["budget_check"]["scan_tail_bytes"] = value
        with mock.patch.object(router, "_budget_tail_lines", side_effect=spy):
            self.go(s)
        return seen.get("n")

    def test_huge_scan_tail_bytes_clamped_to_8_mib(self):
        self.assertEqual(self._seen(10**12), 8 * 1024 * 1024)

    def test_just_over_8_mib_clamped(self):
        self.assertEqual(self._seen(8 * 1024 * 1024 + 1), 8 * 1024 * 1024)

    def test_exactly_8_mib_kept(self):
        self.assertEqual(self._seen(8 * 1024 * 1024), 8 * 1024 * 1024)

    def test_small_value_kept(self):
        self.assertEqual(self._seen(4000), 4000)

    def test_default_is_2_mib(self):
        self.assertEqual(self._seen(None), 2 * 1024 * 1024)

    def test_zero_or_negative_becomes_at_least_one(self):
        n = self._seen(-5)
        self.assertTrue(n is None or n >= 1)
