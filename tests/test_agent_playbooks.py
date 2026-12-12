import json
import tempfile
import unittest
from pathlib import Path

from groundseg.db import Store
from groundseg.agent import playbooks as pb


def macro(store, tick, beamed_sat, beamed_supply, beamed_price):
    sectors = {"beamed_energy": {"base_price_usd": 480.0, "clearing_price_usd": beamed_price,
                                 "saturation_ratio": beamed_sat, "tick_world_supply": beamed_supply},
               "zero_g_manufacturing": {"base_price_usd": 175000.0, "clearing_price_usd": 175000.0,
                                        "saturation_ratio": 0.0, "tick_world_supply": 0.0}}
    store.conn.execute("INSERT INTO market_snapshots(source, tick, data, fetched_at) VALUES ('macro', ?, ?, 0)",
                       (tick, json.dumps({"sectors": sectors})))


class TestPlaybooks(unittest.TestCase):
    def test_detects_crowding_and_switches(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            macro(store, 3000, 0.5, 60, 390)
            self.assertEqual(pb.check_shift(store, None, 3000), "BEAMED_EXPANSION")
            self.assertIsNone(pb.check_shift(store, None, 3010))          # unchanged -> no trigger
            macro(store, 3150, 1.7, 220, 230)
            sh = pb.market_shifts(store)["sectors"]
            self.assertTrue(sh["beamed_energy"]["verdict"].startswith("CROWDING"))
            self.assertTrue(sh["zero_g_manufacturing"]["verdict"].startswith("UNSUPPLIED"))
            new = pb.check_shift(store, None, 3150)
            self.assertIsNotNone(new)
            self.assertNotEqual(new, "BEAMED_EXPANSION")
            self.assertIn("MARKET SIGNAL", pb.playbook_text(store))
            self.assertIn("error", pb.set_active(store, "NOPE", "x", 1, "t"))
            self.assertEqual(pb.set_active(store, "harvest_and_repair+ZERO_G_MANUFACTURING", "why", 3150, "review")["active"],
                             ["HARVEST_AND_REPAIR", "ZERO_G_MANUFACTURING"])
            self.assertIn("ACTIVE PLAYBOOK", pb.playbook_text(store))

    def test_empty_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            self.assertEqual(pb.market_shifts(store), {})
            self.assertEqual(pb.playbook_text(store), "")
