"""Spend controls: per-agent models priced correctly, cadence multiplier."""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from groundseg.agent import llm, org


class ModelForTest(unittest.TestCase):
    def test_overrides_pick_per_agent_model(self):
        with mock.patch.dict(llm.MODEL_OVERRIDES, {"ceo": "claude-fable-5-2", "sup:*": "claude-fable-5-2"}, clear=True):
            self.assertEqual(llm.model_for("ceo", "claude-opus-5-5"), "claude-fable-5-2")
            self.assertEqual(llm.model_for("market", "claude-opus-5-5"), "claude-opus-5-5")
            self.assertEqual(llm.model_for("sup:earth_reykjavik", "claude-opus-5-5"), "claude-fable-5-2")

    def test_unknown_override_model_fails_fast(self):
        with mock.patch.dict(os.environ, {"SWARM_MODEL_OVERRIDES": "ceo=claude-unknown"}):
            with self.assertRaises(SystemExit):
                llm._overrides()

    def test_usage_cost_uses_the_model_that_ran(self):
        u = SimpleNamespace(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)
        self.assertAlmostEqual(llm.usage_cost(u, "claude-opus-5-5"), 24.0)
        self.assertAlmostEqual(llm.usage_cost(u, "claude-fable-5-2"), 48.0)


class CadenceTest(unittest.TestCase):
    def test_multiplier_delays_departments(self):
        market = org.BY_KEY["market"]            # cadence 20 ticks
        last = {d.key: 100 for d in org.DEPARTMENTS}
        with mock.patch.dict(os.environ, {"SWARM_CADENCE_MULT": "1"}):
            self.assertIn("market", org.due_departments(100 + market.cadence_ticks, last, alert=False))
        with mock.patch.dict(os.environ, {"SWARM_CADENCE_MULT": "3"}):
            self.assertNotIn("market", org.due_departments(100 + market.cadence_ticks, last, alert=False))
            self.assertIn("market", org.due_departments(100 + 3 * market.cadence_ticks, last, alert=False))
            self.assertIn("ops", org.due_departments(101, last, alert=True))   # alerts still wake Ops

    def test_bad_multiplier_falls_back_to_one(self):
        with mock.patch.dict(os.environ, {"SWARM_CADENCE_MULT": "fast"}):
            self.assertEqual(org.cadence_mult(), 1.0)


if __name__ == "__main__":
    unittest.main()
