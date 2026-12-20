"""Hole 8 (Fleet Rules v2): only Primo may append greens. Staged 2026-12-03.
Uses the test registry file only; never writes config/greens.yaml.
"""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from src import cli, greens
from tests.test_cli_harness import Base, TEST_GREENS
from tests.test_jevfix2_20261116 import Enforce, na, _fake_result


class TestAppendOnlyPrimo(Base):
    def run_add(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_primo_can_add_and_revoke(self):
        before = self.greens_path.read_bytes()
        rc, out, err = self.run_add("greens", "add", "t4099s17000", "--source", "Chris card test", "--by", "Primo")
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.greens_path.read_bytes().startswith(before))
        body = json.loads(out)
        self.assertEqual(body["appended"]["added_by"], "Primo")
        rc, out, err = self.run_add("greens", "revoke", "t4099s17000", "--source", "withdrawn", "--by", "Primo")
        self.assertEqual(rc, 0, err)

    def test_non_primo_is_refused_and_file_unchanged(self):
        before = self.greens_path.read_bytes()
        for by in ("Engineer", "Abathur", "Loop", "Postmaster", "X Account Crew", "primo", "PRIMO", "Primo "):
            # "Primo " strips to Primo and is allowed; tested separately. skip padded.
            if by.strip() == "Primo":
                continue
            rc, out, err = self.run_add("greens", "add", "t4100s17001", "--source", "should not land", "--by", by)
            self.assertEqual(rc, 2, by)
            self.assertIn("only Primo", err, by)
            self.assertEqual(self.greens_path.read_bytes(), before, by)
            self.assertNotIn("appended", out)

    def test_stripped_primo_is_allowed(self):
        before = self.greens_path.read_bytes()
        rc, out, err = self.run_add("greens", "add", "t4101s17002", "--source", "Chris card test", "--by", "  Primo  ")
        self.assertEqual(rc, 0, err)
        self.assertTrue(self.greens_path.read_bytes().startswith(before))
        self.assertEqual(json.loads(out)["appended"]["added_by"], "Primo")

    def test_append_function_refuses_before_write(self):
        before = self.greens_path.read_bytes()
        with self.assertRaises(ValueError) as cm:
            greens.append("t4102s17003", "green", "x", "Engineer", path=self.greens_path)
        self.assertIn("only Primo", str(cm.exception))
        self.assertEqual(self.greens_path.read_bytes(), before)

    def test_others_can_still_cite_a_recorded_id(self):
        # Citation is a check, not an append. Any caller may check and use a recorded id.
        rc, out, err = self.run_add("greens", "check", "t1s2")
        self.assertEqual(rc, 0, err)
        body = json.loads(out)
        self.assertTrue(body["valid"])
        self.assertEqual(body["status"], "valid")
        # A recorded id still clears a needs_approval run (citation, not an add).
        _, out, _ = Enforce.call(self, na(green="t1s2"), _fake_result("account", 0.2))
        self.assertEqual(json.loads(out)["choice"], "proceed")

    def test_live_registry_path_is_not_touched(self):
        # The harness points JEV_GREENS_PATH at a temp file. Default path must stay unused.
        live = Path("/workspace/grok-bot-jev/config/greens.yaml")
        self.assertTrue(live.exists())
        self.assertNotEqual(Path(os.environ["JEV_GREENS_PATH"]).resolve(), live.resolve())
