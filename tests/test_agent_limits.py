"""Agent-set spending limits stay inside hard bounds, persist, and are logged."""
import tempfile
import unittest
from pathlib import Path

from groundseg.agent.gate import GateConfig
from groundseg.agent.limits import MAX_TEST_BUDGET, MIN_RESERVE, SpendingLimits
from groundseg.db import Store


class LimitsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        self.cash = 4_000_000.0
        self.cfg = GateConfig(stop_file=Path(self.tmp.name) / "STOP")
        self.lim = SpendingLimits(self.store, self.cfg, lambda: self.cash)

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults_applied_to_gate(self):
        self.assertEqual(self.cfg.test_budget, 16_000.0)
        self.assertEqual(self.cfg.reserve_floor, MIN_RESERVE)

    def test_raise_within_bounds(self):
        out = self.lim.set({"max_spend_per_cycle": 800_000, "max_spend_per_hour": 1_200_000}, "big vehicle", 3000)
        self.assertEqual(out["applied"]["max_spend_per_cycle"], 800_000)
        self.assertEqual(self.cfg.max_spend_per_cycle, 800_000)
        self.assertEqual(self.cfg.max_spend_per_hour, 1_200_000)

    def test_clamped_to_cash_fraction(self):
        out = self.lim.set({"max_spend_per_cycle": 3_000_000}, "too much", 1)
        self.assertEqual(self.cfg.max_spend_per_cycle, 1_000_000)  # 25% of $4M
        self.assertIn("max_spend_per_cycle", out["clamped"])
        self.assertGreaterEqual(self.cfg.max_spend_per_hour, self.cfg.max_spend_per_cycle)

    def test_reserve_cannot_go_below_500k_and_test_budget_capped(self):
        self.lim.set({"reserve_floor": 100_000, "test_budget": 1_000_000}, "x", 1)
        self.assertEqual(self.cfg.reserve_floor, MIN_RESERVE)
        self.assertEqual(self.cfg.test_budget, MAX_TEST_BUDGET)

    def test_persists_and_logs(self):
        self.lim.set({"test_budget": 20_000}, "more stand runs", 42)
        cfg2 = GateConfig(stop_file=Path(self.tmp.name) / "STOP")
        SpendingLimits(self.store, cfg2, lambda: self.cash)
        self.assertEqual(cfg2.test_budget, 20_000)
        h = self.lim.history()
        self.assertEqual(h[0]["field"], "test_budget")
        self.assertEqual(h[0]["tick"], 42)

    def test_on_change_callback_and_empty_request(self):
        seen = []
        lim = SpendingLimits(self.store, self.cfg, lambda: self.cash, on_change=seen.append)
        lim.set({"reserve_floor": 700_000}, "safer", 1)
        self.assertEqual(seen[-1]["reserve_floor"], 700_000)
        self.assertTrue(lim.set({}, "nothing")["_error"])

    def test_unknown_cash_keeps_base_caps(self):
        lim = SpendingLimits(self.store, self.cfg, lambda: None)
        lim.set({"max_spend_per_cycle": 2_000_000}, "x", 1)
        self.assertEqual(self.cfg.max_spend_per_cycle, 450_000)


if __name__ == "__main__":
    unittest.main()
