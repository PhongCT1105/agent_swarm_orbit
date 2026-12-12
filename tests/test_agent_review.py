import json
import tempfile
import unittest
from pathlib import Path

from groundseg.db import Store
from groundseg.agent import review


def pulse(store, tick, health, temp, beamed=0.0, cash=1e6):
    data = {"cash": cash, "beamed_power_revenue_usd": beamed,
            "assemblies": [{"assembly_id": "asm-1", "label": "g1", "node_id": "leo_return",
                            "health": health, "bus_temp_k": temp}]}
    store.conn.execute("INSERT INTO packets(stream_epoch, seq, kind, tick, data, received_at) VALUES ('e', ?, 'telemetry_pulse', ?, ?, 0)",
                       (tick, tick, json.dumps(data)))


class TestReview(unittest.TestCase):
    def test_detects_accelerating_hot_wear_and_priorities(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            for t in range(0, 61):
                h = 0.9 - 0.0005 * min(t, 30) - 0.005 * max(0, t - 30)
                pulse(store, t, h, 300 + max(0, t - 30) * 1.0, beamed=400.0 * t)
            out = review.ops_review(store)
            w = out["wear"][0]
            self.assertEqual(w["assembly_id"], "asm-1")
            self.assertIn("ACCELERATING", w["flags"])
            self.assertTrue(any(f.startswith("HEATING") for f in w["flags"]))
            self.assertGreater(out["income"]["beamed_per_tick_last_100"], 0)
            self.assertEqual(review.priorities_text(store), "")
            review.set_priorities(store, ["Cool G1 below 310 K (ops)"] * 8, "heat", 60)
            self.assertEqual(len(review.get_priorities(store)["items"]), review.MAX_PRIORITIES)
            self.assertIn("STANDING PRIORITIES", review.priorities_text(store))
            self.assertIn("error", review.set_priorities(store, [], "x", 1))

    def test_never_raises_on_empty_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = review.ops_review(Store(Path(tmp) / "t.sqlite3"))
            self.assertIn("how_to_use", out)
