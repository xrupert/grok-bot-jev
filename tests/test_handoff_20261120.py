"""Handoff log tests (2026-11-20 Engineer, Chris standing green t3294s13298). Logging only, no Jev call."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from src import cli, router


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dec = Path(self.tmp.name) / "decisions.jsonl"
        cfg = {"logging": {"path": str(Path(self.tmp.name) / "runs.jsonl"), "decisions_path": str(self.dec)}}
        p = mock.patch.object(router, "load_config", lambda: dict(cfg))
        p.start(); self.addCleanup(p.stop)

    def run_cli(self, args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(args)
        return rc, out.getvalue(), err.getvalue()

    def rows(self):
        return [json.loads(l) for l in self.dec.read_text().splitlines()] if self.dec.exists() else []

    def test_logs_one_row(self):
        with mock.patch.object(router, "route_task", side_effect=AssertionError("no Jev call")):
            rc, out, _ = self.run_cli(["handoff", "--from", "Abathur", "--to", "Digger",
                                       "--job", "watch item 3", "--path", "/workspace/x.md"])
        self.assertEqual(rc, 0)
        [row] = self.rows()
        self.assertEqual(row["decision_type"], "handoff")
        self.assertEqual(row["caller"], "Abathur")
        self.assertEqual(row["target"], "Digger")
        self.assertEqual(row["job"], "watch item 3")
        self.assertEqual(row["path"], "/workspace/x.md")
        self.assertEqual(row["choice"], "logged")
        self.assertEqual(row["acted_on"], "log_only")
        self.assertEqual(row["green"], "t3294s13298")
        self.assertEqual(row["cost_cents"], 0)
        self.assertIn("ts", row)
        self.assertEqual(json.loads(out)["logged"], True)

    def test_missing_field_is_usage_error_and_writes_nothing(self):
        rc, _, err = self.run_cli(["handoff", "--from", "Abathur", "--job", "x"])
        self.assertEqual(rc, cli.EXIT_USAGE)
        self.assertIn("--to", err)
        self.assertEqual(self.rows(), [])

    def test_never_blocks_on_missing_key(self):
        with mock.patch.object(router, "key_present", return_value=False, create=True):
            rc, _, _ = self.run_cli(["handoff", "--from", "A", "--to", "B", "--job", "j"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.rows()), 1)


if __name__ == "__main__":
    unittest.main()
