import unittest
import json
from strategy.evaluate import HERE, audit, price, score, evaluate


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((HERE / "scenarios.json").read_text())
        self.m = self.config["markets"]["beamed_energy"]
        self.p = self.config["projects"][0]
        self.world = (0, 1, 0.5)

    def test_live_price(self):
        self.assertAlmostEqual(
            price(self.m, self.m["tick_world_supply"]), 440.668962896, places=6
        )
        self.assertEqual(price(self.m, 0), 480)

    def test_historical_counter(self):
        self.assertEqual(
            audit(HERE.parent / "flight-ops/results/mission_timeline.csv"),
            (752, 829, 77256.72),
        )

    def test_late_or_failed_project(self):
        for change in [dict(delay=50), dict(failure_probability=1)]:
            self.assertEqual(
                score(self.p | change, self.m, 50, self.world), -self.p["cost"]
            )

    def test_rival_pressure(self):
        self.assertGreater(
            score(self.p, self.m, 50, self.world),
            score(self.p, self.m, 50, (3, 1, 0.5)),
        )

    def test_wreck_loses_terminal_value(self):
        p = self.p | dict(terminal_value=100, output=0, cost=0)
        self.assertEqual(score(p, self.m, 1, self.world), 100)
        self.assertEqual(score(p, self.m, 51, self.world), 0)

    def test_repeatable_cash_first(self):
        rows = evaluate(self.config, 300)
        self.assertEqual(rows, evaluate(self.config, 300))
        self.assertEqual(rows[0][0], "Hold cash")
        self.assertEqual(rows[-1][3], 1)
