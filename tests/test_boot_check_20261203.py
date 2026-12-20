"""Rule 8.1 / hole 5 optional Jev boot check (Fleet Rules v2, standing-t4014u-fleet-rules-v2).
Plugs into router.boot_check_hook (hole 4). Default OFF. Mocked API only; no paid calls.
Amendment 2: only a Free run that says read_only=true skips boot. Hole 5: a down ops ledger lets
Free read-only work through and blocks everything else.
"""
from __future__ import annotations

import json, os, shutil, sys, tempfile, unittest
from unittest import mock

from src import router
from tests.test_cli_harness import _fake_result
from tests.test_jevfix2_20261116 import Enforce, cg, na

GATE = "/workspace/fleet-ops/p0-ledger-2026-10-22/gate-2244"
STAGED_OPS = GATE + "/stage-20261203-eng-ops-ledger-booted/src"


def _find(name):
    for d in (GATE, STAGED_OPS):
        if os.path.exists(os.path.join(d, name)):
            return os.path.join(d, name)
    raise unittest.SkipTest(f"{name} not found (ops ledger tooling not landed or staged)")


class BootBase(Enforce):
    def setUp(self):
        super().setUp()
        self.ops_dir = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, self.ops_dir, True)
        shutil.copy(os.path.join(GATE, "ledger.py"), self.ops_dir)
        shutil.copy(_find("ops_ledger.py"), self.ops_dir)
        self.ledger_path = os.path.join(self.ops_dir, "ops-ledger", "booted.jsonl")
        self.cfg["boot_check"] = {"mode": "enforce", "ledger_dir": self.ops_dir, "ledger_path": self.ledger_path}
        sys.modules.pop("ops_ledger", None); sys.modules.pop("ledger", None)
        self.addCleanup(lambda: (sys.modules.pop("ops_ledger", None), sys.modules.pop("ledger", None)))
        if self.ops_dir not in sys.path: sys.path.insert(0, self.ops_dir)
        self.addCleanup(lambda: sys.path.remove(self.ops_dir) if self.ops_dir in sys.path else None)
        import ops_ledger
        self.ops = ops_ledger

    def boot(self, bot="Loop", session="s1", n=0):
        r = self.ops.boot(bot, session, n, path=self.ledger_path, down_report=os.path.join(self.ops_dir, "down.log"))
        self.assertEqual(r["status"], "BOOTED"); return r

    def run_no_jev(self, state):
        with mock.patch.object(router, "system_one", side_effect=AssertionError("Jev called")):
            return self.run_cli(state)


class TestDefaultOff(BootBase):
    def test_no_config_changes_nothing(self):
        self.cfg.pop("boot_check")
        _, out, _ = self.call(cg(green="t1s2", action_class="Per-item", session_id="s1"), _fake_result("coding", 0.9))
        self.assertEqual(json.loads(out)["choice"], "proceed")
        self.assertIsNone(self.decisions()[-1].get("boot_status"))

    def test_mode_off_changes_nothing(self):
        self.cfg["boot_check"]["mode"] = "off"
        _, out, _ = self.call(cg(green="t1s2", action_class="Per-item"), _fake_result("coding", 0.9))
        self.assertEqual(json.loads(out)["choice"], "proceed")

    def test_hook_without_cfg_is_still_a_noop(self):
        self.assertIsNone(router.boot_check_hook({"caller": "Engineer"}, "free"))
        self.assertIsNone(router.boot_check_hook({"caller": "Engineer"}, "per-item"))


class TestEnforce(BootBase):
    def test_no_booted_row_blocks_non_free(self):
        for st, want in ((cg(green="t1s2", action_class="Per-item", session_id="s1"), "hold"),
                         (na(green="t1s2", action="draft", action_class="Hard rail", session_id="s1"), "ask_chris"),
                         (cg(green="t1s2", session_id="s1"), "hold")):          # missing class is Per-item
            rc, out, err = self.run_no_jev(st)
            self.assertEqual(json.loads(out)["choice"], want, st)
            row = self.decisions()[-1]
            self.assertEqual((row["reason"], row["boot_status"]), ("no_booted_row", "not_booted"))
            self.assertEqual(row["acted_on"], "boot_check")
            self.assertFalse(os.path.exists(self.ledger_path))     # the check never writes a booted row

    def test_booted_for_this_session_proceeds(self):
        self.boot(session="s1")
        _, out, _ = self.call(cg(green="t1s2", action_class="Per-item", session_id="s1"), _fake_result("coding", 0.9))
        self.assertEqual(json.loads(out)["choice"], "proceed")
        self.assertEqual(self.decisions()[-1]["boot_status"], "booted")

    def test_new_session_must_boot_again(self):
        self.boot(session="s1")
        _, out, _ = self.run_no_jev(cg(green="t1s2", action_class="Per-item", session_id="s2"))   # reset or summary
        self.assertEqual(json.loads(out)["choice"], "hold")
        _, out, _ = self.run_no_jev({**cg(green="t1s2", action_class="Per-item", session_id="s1"), "caller": "Postmaster"})
        self.assertEqual(json.loads(out)["choice"], "hold")            # another bot's boot does not count

    def test_missing_session_id_blocks(self):
        self.boot(session="s1")
        _, out, _ = self.run_no_jev(cg(green="t1s2", action_class="Per-item"))
        self.assertEqual(json.loads(out)["choice"], "hold")

    def test_free_read_only_skips_boot(self):
        _, out, _ = self.call(cg(green="", action_class="Free", read_only=True, session_id="s1"), _fake_result("coding", 0.9))
        self.assertEqual(json.loads(out)["choice"], "proceed")
        self.assertEqual(self.decisions()[-1]["boot_status"], "read_only_skips_boot")

    def test_amendment_2_free_build_must_boot(self):
        for extra in ({}, {"read_only": False}, {"read_only": "yes"}, {"read_only": 1}):
            _, out, _ = self.run_no_jev(cg(green="", action_class="Free", session_id="s1", **extra))
            self.assertEqual(json.loads(out)["choice"], "hold", extra)
            self.assertEqual(self.decisions()[-1]["reason"], "no_booted_row", extra)
        self.boot(session="s1")
        _, out, _ = self.call(cg(green="", action_class="Free", session_id="s1"), _fake_result("coding", 0.9))
        self.assertEqual(json.loads(out)["choice"], "proceed")

    def test_read_only_flag_does_not_help_other_classes_or_never_free_actions(self):
        for st in (cg(green="t1s2", action_class="Per-item", read_only=True),
                   cg(green="t1s2", action_class="Hard rail", read_only=True),
                   cg(green="t1s2", action_class="Free", action="publish", read_only=True),   # bumped to per-item by hole 4
                   cg(green="t1s2", action_class="Free", action="delete", read_only=True)):
            _, out, _ = self.run_no_jev(st)
            self.assertEqual(json.loads(out)["choice"], "hold", st)

    def test_does_not_infer_read_only_from_wording(self):
        _, out, _ = self.run_no_jev(cg(goal="read-only look, nothing changes", green="", action_class="Free", session_id="s1"))
        self.assertEqual(json.loads(out)["choice"], "hold")

    def test_gate_off_bypass_is_untouched(self):
        self.cfg["gate"] = "off"
        _, out, _ = self.run_no_jev(cg(green="t1s2", action_class="Per-item"))
        self.assertEqual(json.loads(out)["choice"], "proceed")

    def test_log_only_mode_logs_but_does_not_block(self):
        self.cfg["boot_check"]["mode"] = "log_only"
        _, out, _ = self.call(cg(green="t1s2", action_class="Per-item", session_id="s1"), _fake_result("coding", 0.9))
        self.assertEqual(json.loads(out)["choice"], "proceed")
        row = self.decisions()[-1]
        self.assertEqual(row["boot_status"], "not_booted"); self.assertEqual(row["boot_would_block"], "no_booted_row")


class TestHole5LedgerDown(BootBase):
    def corrupt(self):
        self.boot(session="s1")
        with open(self.ledger_path) as f: raw = f.read().replace('"Loop"', '"Mallory"')
        with open(self.ledger_path, "w") as f: f.write(raw)

    def test_corrupt_ledger_blocks_non_free_allows_free_read_only(self):
        self.corrupt()
        _, out, _ = self.run_no_jev(cg(green="t1s2", action_class="Per-item", session_id="s1"))
        self.assertEqual(json.loads(out)["choice"], "hold")
        row = self.decisions()[-1]
        self.assertEqual((row["reason"], row["boot_status"]), ("boot_ledger_down", "ledger_down"))
        _, out, _ = self.call(cg(green="", action_class="Free", read_only=True, session_id="s1"), _fake_result("coding", 0.9))
        self.assertEqual(json.loads(out)["choice"], "proceed")
        self.assertEqual(self.decisions()[-1]["boot_status"], "ledger_down")
        _, out, _ = self.run_no_jev(cg(green="", action_class="Free", session_id="s1"))      # build, not read-only
        self.assertEqual(json.loads(out)["choice"], "hold")

    def test_missing_ops_module_counts_as_down(self):
        self.cfg["boot_check"]["ledger_dir"] = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, self.cfg["boot_check"]["ledger_dir"], True)
        sys.modules.pop("ops_ledger", None); sys.modules.pop("ledger", None)
        sys.path.remove(self.ops_dir)
        _, out, _ = self.run_no_jev(cg(green="t1s2", action_class="Per-item", session_id="s1"))
        self.assertEqual(json.loads(out)["choice"], "hold")
        self.assertEqual(self.decisions()[-1]["reason"], "boot_ledger_down")
        _, out, _ = self.call(cg(green="", action_class="Free", read_only=True), _fake_result("coding", 0.9))
        self.assertEqual(json.loads(out)["choice"], "proceed")

    def test_boot_check_cannot_deadlock_the_fixer(self):
        # fixer path: Free read-only inspection proceeds while the ledger is down; the check never raises
        self.corrupt()
        rc, out, err = self.call(cg(green="", action_class="Free", read_only=True), _fake_result("coding", 0.9))[0:3]
        self.assertEqual(rc, 0, err)


if __name__ == "__main__":
    unittest.main()
