import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from groundseg.db import Store
from groundseg.agent import revenue as rv

ME = "co-me"
EMPTY_TARIFF = {"depot_price_per_t": {}, "pad_fee_per_landing": None, "power_price_per_kwh": None,
                "public_access": False, "relay_price_per_cmd": None, "shipyard_fee_per_t": None}


def _snap():
    return {
        "tick": 4000, "company_id": ME,
        "blueprints": {"bp-yard": {"modules": ["shipyard_core", "solar_array"]},
                       "bp-sat": {"modules": ["solar_power_transmitter", "radiator"], "beam_capacity_kw": 0.0},
                       "bp-cap": {"modules": ["heatshield"]}},
        "assemblies": {
            "asm-yard": {"label": "yard", "blueprint_id": "bp-yard", "node_id": "leo_return", "health": 0.6,
                         "utility_tariff": dict(EMPTY_TARIFF)},
            "asm-sat": {"label": "sat", "blueprint_id": "bp-sat", "node_id": "leo_return", "health": 0.4,
                        "utility_tariff": dict(EMPTY_TARIFF)},
            "asm-cap": {"label": "cap", "blueprint_id": "bp-cap", "node_id": "leo_return", "health": 1.0},
        },
        "inventories": {"leo_return": {"structural_parts": 4.0, "avionics": 0.3, "metals": 10.0},
                        "earth_wallops": {"lox": 400.0}},
        "earth_pads": {"earth_wallops": {"launch_fee_usd": 2000.0, "dish_peering_fee_usd": 40.0, "public_access": True}},
        "node_links": {"leo_return": {"peered_provider": "co-x", "peering_fee_usd": 19.0}},
        "resting_orders": [],
    }


def _markets():
    return {
        "rfps": {"rfps": [
            {"id": "open_rfp", "kind": "sustained_power", "bid_deadline_tick": 4100, "deadline_tick": 6000,
             "payout": 100000.0, "bid_count": 0, "my_bid": None, "target_node": "leo_return"},
            {"id": "closed_rfp", "kind": "x", "bid_deadline_tick": 300, "payout": 5e5, "my_bid": None}],
            "public_utilities": [
                {"company_id": "co-a", "node_id": "leo_return", "tariff": {"shipyard_fee_per_t": 2500.0, "power_price_per_kwh": 0.35}},
                {"company_id": "co-b", "node_id": "leo_return", "tariff": {"shipyard_fee_per_t": 5500.0}},
                {"company_id": "co-c", "node_id": "llo_depot", "tariff": {"shipyard_fee_per_t": 100.0}}]},
        "listings": {"listings": [{"company_id": "co-a", "node_id": "earth_mojave", "service_kind": "launch_rideshare",
                                   "unit_price": 799.0}]},
        "orderbook": {"orders": [
            {"company_id": "co-a", "node_id": "leo_return", "commodity": "structural_parts", "side": "buy", "limit_price": 3950.0},
            {"company_id": "co-b", "node_id": "leo_return", "commodity": "metals", "side": "sell", "limit_price": 1200.0}]},
    }


def _store(tmp, snap=None, markets=None):
    store = Store(Path(tmp) / "t.sqlite3")
    if snap is not None:
        store.snapshot("state_snapshots", snap.get("tick"), "telemetry_compact", snap)
    for src, data in (markets or {}).items():
        store.conn.execute("INSERT INTO market_snapshots(source, tick, data, fetched_at) VALUES (?, 4000, ?, 0)",
                           (src, json.dumps(data)))
    return store


class TestRevenue(unittest.TestCase):
    def test_ideas(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, _snap(), _markets())
            ideas = rv.revenue_opportunities(store, None)
            kinds = [i["action"]["kind"] for i in ideas]
            # shipyard tariff ranks first, undercuts cheapest rival at the same node
            self.assertEqual(ideas[0]["action"]["assembly_id"], "asm-yard")
            t = ideas[0]["action"]["tariff"]
            self.assertEqual(set(t), set(EMPTY_TARIFF))
            self.assertEqual(t["shipyard_fee_per_t"], 2250.0)
            self.assertTrue(t["public_access"])
            self.assertEqual(ideas[0]["owner_department"], "bizdev")
            sat = next(i for i in ideas if i["action"].get("assembly_id") == "asm-sat")
            self.assertAlmostEqual(sat["action"]["tariff"]["power_price_per_kwh"], 0.32, places=2)
            self.assertIn("beam_capacity_kw=0", sat["risks"])
            self.assertFalse(any(i["action"].get("assembly_id") == "asm-cap" for i in ideas))
            # sell orders: 2 damaged assets -> reserve 2 t parts, 0.4 t avionics
            sells = {i["action"]["commodity"]: i["action"] for i in ideas if i["action"]["kind"] == "post_market_order"}
            self.assertAlmostEqual(sells["structural_parts"]["quantity"], 2.0)
            self.assertEqual(sells["structural_parts"]["limit_price"], 3950.0)
            self.assertAlmostEqual(sells["metals"]["limit_price"], 1188.0)
            self.assertNotIn("avionics", sells)
            self.assertNotIn("lox", sells)
            self.assertTrue(all(i["owner_department"] == "treasury" for i in ideas if i["action"]["kind"] == "post_market_order"))
            # only the open RFP
            bids = [i["action"] for i in ideas if i["action"]["kind"] == "submit_rfp_bid"]
            self.assertEqual([b["rfp_id"] for b in bids], ["open_rfp"])
            self.assertGreaterEqual(bids[0]["ask_payout"], 35000.0)
            # pad: no rivals at wallops, dish undercut by peer at 19
            pad = next(i for i in ideas if i["action"]["kind"] == "set_earth_pad_tariff")
            self.assertIn("no rival", pad["evidence"])
            self.assertLess(pad["action"]["dish_peering_fee_usd"], 19.0)
            self.assertEqual([i["rank"] for i in ideas], list(range(1, len(ideas) + 1)))
            self.assertIn("set_utility_tariff", kinds)
            txt = rv.revenue_text(store, None)
            self.assertTrue(txt.startswith("REVENUE IDEAS"))
            self.assertLess(len(txt), 600)

    def test_already_published_tariff_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = _snap()
            snap["assemblies"]["asm-yard"]["utility_tariff"] = dict(EMPTY_TARIFF, public_access=True, shipyard_fee_per_t=2250.0)
            ideas = rv.revenue_opportunities(_store(tmp, snap, _markets()), None)
            self.assertFalse(any(i["action"].get("assembly_id") == "asm-yard" for i in ideas))

    def test_empty_and_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            self.assertEqual(rv.revenue_opportunities(store, None), [])
            self.assertEqual(rv.revenue_text(store, None), "")
            ctx = SimpleNamespace(store=store, state=None)
            tools = rv.revenue_tools(ctx)
            self.assertEqual([t.name for t in tools], ["revenue_opportunities"])
            self.assertEqual(tools[0].handler({}), {"ideas": []})


if __name__ == "__main__":
    unittest.main()
