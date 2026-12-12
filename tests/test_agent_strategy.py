"""Dynamic budget strategy engine (offline: temp Store, synthetic pulses/leaderboards, fake client)."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from groundseg.agent.memory import AgentMemory
from groundseg.agent.org import DEPARTMENTS
from groundseg.agent.state import GameState
from groundseg.agent.strategy import MATCH_END_TICK, BudgetStrategist, Phase, strategy_tools
from groundseg.agent.tools import ToolSpec
from groundseg.db import Store

CID = "co-test"


class FakeClient:
    """The strategist must never need the network; any call is a test failure."""

    def __getattr__(self, name):
        raise AssertionError(f"strategist touched the client: {name}")


class StrategyTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "t.sqlite3")
        self.mem = AgentMemory(self.store)
        self.state = GameState(self.store, FakeClient())
        self.store.set_meta("hello", {"company_id": CID, "kind": "hello"})
        self.seq = 0
        self.strat = BudgetStrategist(self.state, self.mem, self.store)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------ helpers
    def pulse(self, tick: int, cash: float, beamed: float = 0.0, compute: float = 0.0) -> None:
        self.seq += 1
        self.store.ingest(1, [{"seq": self.seq, "tick": tick, "kind": "telemetry_pulse",
                               "data": {"tick": tick, "cash": cash, "beamed_power_revenue_usd": beamed,
                                        "orbital_compute_revenue_usd": compute, "assemblies": []}}])

    def leaderboard(self, tick: int, utility: float, rival_utility: float = 99_999.0) -> None:
        self.store.snapshot("market_snapshots", tick, "leaderboard", {"leaderboard": [
            {"rank": 1, "score": {"company_id": "co-rival", "utility_revenue": rival_utility}},
            {"rank": 2, "score": {"company_id": CID, "utility_revenue": utility}},
        ]})

    def scenario(self, now_tick: int = 300, cash: float = 3_000_000.0) -> None:
        """Pulses before/after agent start (first spend at tick 150), leaderboard utility, spend ledger."""
        old = time.time() - 7200  # outside the 1 h window: does not raise the dynamic floor
        self.pulse(100, 1_000_000.0, beamed=1_000.0)
        self.pulse(120, 1_000_000.0, beamed=2_000.0)
        self.leaderboard(140, 500.0)
        self.mem.record_spend(150, 10_000.0, "launch:capex", now=old)
        self.mem.record_spend(160, 2_600.0, "ops:routine", now=old)
        self.mem.record_spend(170, 1_000.0, "bizdev:bond", now=old)
        self.mem.record_spend(170, 750.0, "test_stand", now=old)
        self.leaderboard(290, 4_500.0)
        self.pulse(now_tick, cash, beamed=12_000.0, compute=3_000.0)


class TestPhase(StrategyTestBase):
    def test_boundaries(self):
        cases = [(0, "build"), (MATCH_END_TICK - 6001, "build"), (MATCH_END_TICK - 6000, "compound"),
                 (MATCH_END_TICK - 2500, "compound"), (MATCH_END_TICK - 2499, "harvest"),
                 (MATCH_END_TICK - 600, "harvest"), (MATCH_END_TICK - 599, "endgame"),
                 (MATCH_END_TICK, "endgame"), (MATCH_END_TICK + 50, "endgame")]
        for tick, name in cases:
            with self.subTest(tick=tick):
                ph = self.strat.phase(tick)
                self.assertIsInstance(ph, Phase)
                self.assertEqual(ph.name, name)
                self.assertEqual(ph.remaining_ticks, max(0, MATCH_END_TICK - tick))
                self.assertEqual(ph.max_payback_ticks, int(ph.remaining_ticks * 0.5))
                self.assertTrue(ph.note)

    def test_endgame_note_and_default_tick(self):
        self.assertIn("deployed and appraised", self.strat.phase(MATCH_END_TICK - 100).note)
        self.pulse(7_000, 1_000_000.0)
        self.assertEqual(self.strat.phase().name, "compound")
        self.assertEqual(self.strat.phase().remaining_ticks, MATCH_END_TICK - 7_000)

    def test_unknown_tick_does_not_raise(self):
        ph = self.strat.phase()
        self.assertEqual(ph.name, "build")


class TestDynamicFloor(StrategyTestBase):
    def test_reserve_when_quiet(self):
        self.assertEqual(self.strat.dynamic_floor(), 500_000.0)
        self.mem.record_spend(1, 900_000.0, "launch:capex", now=time.time() - 4000)  # outside the hour
        self.assertEqual(self.strat.dynamic_floor(), 500_000.0)

    def test_doubles_recent_burn(self):
        self.mem.record_spend(1, 200_000.0, "launch:capex")
        self.mem.record_spend(2, 150_000.0, "ops:routine", now=time.time() - 1800)
        self.assertEqual(self.strat.dynamic_floor(), 700_000.0)

    def test_custom_reserve(self):
        s = BudgetStrategist(self.state, self.mem, self.store, reserve_floor=1_000_000.0)
        self.mem.record_spend(1, 100_000.0, "ops:routine")
        self.assertEqual(s.dynamic_floor(), 1_000_000.0)


class TestRevenueAndScorecard(StrategyTestBase):
    def test_revenue_since(self):
        self.scenario()
        rev = self.strat.revenue_since(150)
        self.assertAlmostEqual(rev["beamed"], 10_000.0)   # baseline = last pulse at/before 150 (tick 120)
        self.assertAlmostEqual(rev["compute"], 3_000.0)
        self.assertAlmostEqual(rev["utility"], 4_000.0)   # our row only, not the rival's
        self.assertAlmostEqual(rev["total"], 17_000.0)

    def test_revenue_since_empty_store(self):
        rev = self.strat.revenue_since(0)
        self.assertEqual((rev["beamed"], rev["compute"], rev["utility"], rev["total"]), (0.0, 0.0, 0.0, 0.0))

    def test_scorecard(self):
        self.scenario()
        sc = self.strat.scorecard()
        self.assertEqual(set(sc), {d.key for d in DEPARTMENTS})
        self.assertAlmostEqual(sc["launch"]["spent"], 10_000.0)
        self.assertAlmostEqual(sc["launch"]["attributed_revenue"], 0.4 * 13_000.0)
        self.assertAlmostEqual(sc["launch"]["roi"], (5_200.0 - 10_000.0) / 10_000.0)
        self.assertAlmostEqual(sc["engineering"]["attributed_revenue"], 0.2 * 13_000.0)
        self.assertIsNone(sc["engineering"]["roi"])            # nothing spent
        self.assertAlmostEqual(sc["ops"]["roi"], (5_200.0 - 2_600.0) / 2_600.0)
        self.assertAlmostEqual(sc["bizdev"]["attributed_revenue"], 4_000.0)
        self.assertAlmostEqual(sc["bizdev"]["roi"], 3.0)
        self.assertEqual(sc["treasury"]["attributed_revenue"], 0.0)
        self.assertEqual(sc["exploration"]["spent"], 0.0)      # "test_stand" has no dept prefix

    def test_scorecard_without_spend(self):
        self.pulse(100, 1_000_000.0, beamed=5_000.0)
        sc = self.strat.scorecard()
        for dept, row in sc.items():
            self.assertEqual(row["spent"], 0.0, dept)
            self.assertIsNone(row["roi"], dept)


class TestRecommend(StrategyTestBase):
    def test_sums_within_investable(self):
        self.scenario(cash=3_000_000.0)
        rec = self.strat.recommend()
        self.assertEqual(rec["phase"]["name"], "build")
        self.assertEqual(rec["cash"], 3_000_000.0)
        self.assertEqual(rec["dynamic_floor"], 500_000.0)
        self.assertEqual(rec["investable"], 2_500_000.0)
        budgets = rec["budgets"]
        self.assertEqual(set(budgets), {d.key for d in DEPARTMENTS})
        self.assertLessEqual(sum(budgets.values()), rec["investable"])
        for v in budgets.values():
            self.assertEqual(v % 1000, 0)
        self.assertEqual(budgets["market"], 0)
        self.assertIsInstance(rec["rules"], list)
        self.assertTrue(all(isinstance(r, str) for r in rec["rules"]))
        self.assertTrue(any("payback" in r for r in rec["rules"]))
        self.assertTrue(any("floor" in r for r in rec["rules"]))
        self.assertIn("launch", rec["scorecard"])
        json.dumps(rec)  # JSON-serialisable

    def test_roi_tilt(self):
        self.scenario()
        rec = self.strat.recommend()
        w = rec["weights"]
        self.assertAlmostEqual(sum(w.values()), 0.90, places=6)      # renormalised to the build total
        # untilted: launch .35 > ops .15; tilted: launch x0.52, ops x2.0, bizdev x2.0 (clamped from 4.0)
        self.assertGreater(rec["budgets"]["ops"], rec["budgets"]["launch"])
        self.assertAlmostEqual(w["ops"] / w["bizdev"], 0.15 / 0.10, places=6)
        self.assertAlmostEqual(w["engineering"] / w["treasury"], 0.15 / 0.05, places=6)  # both roi None
        self.assertLess(w["launch"] / w["engineering"], 0.35 / 0.15)

    def test_no_investable_cash(self):
        self.pulse(300, 400_000.0)
        rec = self.strat.recommend()
        self.assertEqual(rec["investable"], 0.0)
        self.assertTrue(all(v == 0 for v in rec["budgets"].values()))

    def test_phase_weights_compound_and_harvest(self):
        self.pulse(MATCH_END_TICK - 3000, 1_500_000.0)
        rec = self.strat.recommend()
        self.assertEqual(rec["phase"]["name"], "compound")
        self.assertEqual(rec["budgets"]["launch"], 300_000.0)
        self.assertEqual(rec["budgets"]["ops"], 200_000.0)
        rec = self.strat.recommend(MATCH_END_TICK - 1000)
        self.assertEqual(rec["phase"]["name"], "harvest")
        self.assertEqual(rec["budgets"]["exploration"], 0)
        self.assertEqual(rec["budgets"]["ops"], 250_000.0)

    def test_endgame_zeroes_launch(self):
        self.scenario(now_tick=MATCH_END_TICK - 300, cash=5_000_000.0)
        rec = self.strat.recommend()
        self.assertEqual(rec["phase"]["name"], "endgame")
        b = rec["budgets"]
        for dept in ("launch", "engineering", "bizdev", "exploration", "market"):
            self.assertEqual(b[dept], 0, dept)
        self.assertGreater(b["ops"], 0)
        self.assertLessEqual(sum(b.values()), 0.15 * rec["investable"] + 1)
        self.assertTrue(any("no new launches" in r and str(MATCH_END_TICK) in r for r in rec["rules"]))


class TestApplyIfUnset(StrategyTestBase):
    def test_only_zero_budgets(self):
        self.pulse(300, 2_500_000.0)
        self.mem.set_department_budget("launch", 123_000.0, "ceo")
        applied = self.strat.apply_if_unset()
        self.assertNotIn("launch", applied)
        self.assertEqual(self.mem.department_budget("launch"), 123_000.0)
        self.assertIn("ops", applied)
        self.assertEqual(self.mem.department_budget("ops"), applied["ops"])
        self.assertNotIn("market", applied)                  # recommended 0: nothing to set
        hist = self.mem.budget_history("ops")
        self.assertEqual(hist[0]["reason"], "strategist default")
        # second call: everything already set
        self.assertEqual(self.strat.apply_if_unset(), {})


class TestTools(StrategyTestBase):
    def test_names_and_shapes(self):
        tools = strategy_tools(self.strat)
        self.assertEqual([t.name for t in tools], ["budget_advice", "department_scorecard", "match_phase"])
        for t in tools:
            self.assertIsInstance(t, ToolSpec)
            self.assertEqual(t.input_schema["type"], "object")
            self.assertFalse(t.input_schema["additionalProperties"])
        self.scenario()
        by = {t.name: t for t in tools}
        self.assertEqual(by["match_phase"].handler({"tick": MATCH_END_TICK - 10})["name"], "endgame")
        self.assertIn("budgets", by["budget_advice"].handler({}))
        self.assertIn("ops", by["department_scorecard"].handler({}))
        for t in tools:
            json.dumps(t.handler({}))

    def test_never_raise(self):
        tools = strategy_tools(self.strat)
        for t in tools:
            for bad in ({"tick": "soon"}, {"tick": None}, None, {"tick": [1]}):
                with self.subTest(tool=t.name, args=bad):
                    out = t.handler(bad)
                    self.assertIsInstance(out, dict)
        self.store.close()  # broken store: handlers report errors as data
        for t in tools:
            with self.subTest(tool=t.name, closed=True):
                out = t.handler({})
                self.assertIn("error", out)
        self.store = Store(":memory:")  # so tearDown can close something


if __name__ == "__main__":
    unittest.main()
