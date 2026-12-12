"""Tests for the doc-grounded cost rules in groundseg.agent.costs (offline, stdlib only).

Rules come from data/docs/skill.md (spot ask = mid * (1 + spread/2) * exp AMM impact; 50 bps P2P clearing
fee; build cost scaled by manufacturing_cost_mult, +8% insurance; $650k pad + $250k dish; $0.08/t-km surface
freight; 2% credit origination fee) and were checked against real receipts in data/groundseg.sqlite3
(e.g. two back-to-back 348 t LOX buys at $155/t then $170/t: ratio exp(0.00026 * 348) = 1.095).
"""
from __future__ import annotations

import json
import math
import unittest
from pathlib import Path

from groundseg.agent.costs import (CostContext, UNKNOWN_COST, estimate_action_cost, estimate_batch_cost,
                                   spot_buy_cost)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SUNSAT = {"id": "bp-sunsat1", "name": "SunSat-1", "import_cost": 111_000.0, "dry_mass_t": 7.8}
WALLOPS = {"id": "earth_wallops", "lat_deg": 37.843, "lon_deg": -75.478, "manufacturing_cost_mult": 0.90,
           "propellant_cost_mult": 0.93}
KOUROU = {"id": "earth_kourou", "lat_deg": 5.236, "lon_deg": -52.768, "manufacturing_cost_mult": 1.16,
          "propellant_cost_mult": 1.14}


def base_ctx(**kw) -> CostContext:
    args = dict(spot_prices={"lox": 140.4, "lh2": 616.0, "metals": 1312.5},
                blueprints={SUNSAT["id"]: SUNSAT, SUNSAT["name"]: SUNSAT})
    args.update(kw)
    return CostContext(**args)


def spot(tonnes, commodity="lox", node="earth"):
    return {"kind": "spot_trade", "commodity": commodity, "delta_tonnes": tonnes, "node_id": node}


class SpotTradeTests(unittest.TestCase):
    def test_spot_buy_cost_formula(self):
        # integral of mid * 1.07 * exp(k q) dq over [0, 100]
        expect = 140.4 * 1.07 * (math.exp(0.00026 * 100) - 1) / 0.00026
        self.assertAlmostEqual(spot_buy_cost(140.4, 100, k=0.00026), expect, places=6)
        self.assertEqual(spot_buy_cost(140.4, 0, k=0.00026), 0.0)

    def test_buy_pays_ask_plus_impact(self):
        c = base_ctx()
        cost = estimate_action_cost(spot(100), c)
        self.assertAlmostEqual(cost, 140.4 * 1.07 * (math.exp(0.026) - 1) / 0.00026, places=6)
        self.assertGreater(cost, 140.4 * 100 * 1.07)            # impact makes it dearer than ask * qty
        # metals/parts/xenon use the steep k = 0.0052
        m = estimate_action_cost(spot(50, "metals"), c)
        self.assertAlmostEqual(m, 1312.5 * 1.07 * (math.exp(0.0052 * 50) - 1) / 0.0052, places=6)

    def test_sells_and_unknowns(self):
        c = base_ctx()
        self.assertEqual(estimate_action_cost(spot(-100), c), 0.0)
        self.assertEqual(estimate_action_cost(spot(10, "unobtainium"), c), UNKNOWN_COST)
        self.assertEqual(estimate_action_cost(spot("x"), c), UNKNOWN_COST)

    def test_same_tick_buys_compound_in_a_batch(self):
        c = base_ctx()
        one = estimate_action_cost(spot(348), c)
        two = estimate_batch_cost([spot(348), spot(348)], c)
        # the second lot starts where the first left the AMM curve (receipt evidence: $155/t then $170/t)
        self.assertAlmostEqual((two - one) / one, math.exp(0.00026 * 348), places=9)
        # different commodities do not interact
        self.assertAlmostEqual(estimate_batch_cost([spot(348), spot(10, "lh2")], c),
                               one + estimate_action_cost(spot(10, "lh2"), c), places=6)

    def test_hub_price_and_regional_multiplier(self):
        hub = {"earth_kourou": {"lox": 160.056}}
        c = base_ctx(spot_prices_by_hub=hub, spaceports={"earth_wallops": WALLOPS, "earth_kourou": KOUROU},
                     home_spaceport_id="earth_wallops")
        # explicit hub price wins
        self.assertAlmostEqual(estimate_action_cost(spot(100, node="earth_kourou"), c),
                               spot_buy_cost(160.056, 100, k=0.00026), places=6)
        # no hub row: earth mid x the spaceport's propellant multiplier; "earth" means the home spaceport
        self.assertAlmostEqual(estimate_action_cost(spot(100), c), spot_buy_cost(140.4 * 0.93, 100, k=0.00026),
                               places=6)


class BuildTests(unittest.TestCase):
    def test_manufacturing_multiplier_and_insurance(self):
        c = base_ctx(spaceports={"earth_wallops": WALLOPS}, home_spaceport_id="earth_wallops")
        a = {"kind": "build_assembly", "blueprint_id": "SunSat-1", "node_id": "earth_wallops", "packed": True}
        self.assertAlmostEqual(estimate_action_cost(a, c), 99_900.0)        # receipt: kit at Wallops for $99,900
        self.assertAlmostEqual(estimate_action_cost(dict(a, node_id="earth"), c), 99_900.0)
        self.assertAlmostEqual(estimate_action_cost(dict(a, insured=True), c), 99_900.0 * 1.08)
        # unknown spaceport: no multiplier (import cost as-is)
        self.assertAlmostEqual(estimate_action_cost(dict(a, node_id="earth_kourou"), base_ctx()), 111_000.0)

    def test_local_fabrication_is_free_cash(self):
        a = {"kind": "build_assembly", "blueprint_id": "SunSat-1", "node_id": "leo_return",
             "use_local_fabrication": True}
        self.assertEqual(estimate_action_cost(a, base_ctx()), 0.0)

    def test_earth_pad_and_dish(self):
        c = base_ctx()
        self.assertEqual(estimate_action_cost({"kind": "build_earth_pad", "spaceport_id": "earth_kourou"}, c),
                         650_000.0)
        self.assertEqual(estimate_action_cost({"kind": "build_earth_pad", "spaceport_id": "earth_kourou",
                                               "with_ground_dish": True}, c), 900_000.0)


class OtherKindTests(unittest.TestCase):
    def test_market_order_includes_clearing_fee(self):
        o = {"kind": "post_market_order", "commodity": "lox", "limit_price": 100.0, "quantity": 10.0,
             "node_id": "leo_return", "side": "buy"}
        self.assertAlmostEqual(estimate_action_cost(o, base_ctx()), 1_005.0)
        self.assertEqual(estimate_action_cost(dict(o, side="sell"), base_ctx()), 0.0)

    def test_credit(self):
        c = base_ctx()
        self.assertAlmostEqual(estimate_action_cost({"kind": "draw_credit", "amount": 100_000.0}, c), 2_000.0)
        self.assertAlmostEqual(estimate_action_cost({"kind": "repay_credit", "amount": 50_000.0}, c), 50_000.0)
        self.assertEqual(estimate_action_cost({"kind": "repay_credit", "amount": "lots"}, c), UNKNOWN_COST)

    def test_surface_transfer(self):
        c = base_ctx(spaceports={"earth_wallops": WALLOPS, "earth_kourou": KOUROU})
        a = {"kind": "earth_surface_transfer", "from_spaceport": "earth_wallops", "to_spaceport": "earth_kourou",
             "cargo": {"lox": 100.0}}
        cost = estimate_action_cost(a, c)
        # great circle Wallops -> Kourou is ~4,100 km: about $0.08 * 100 t * 4,100 km
        self.assertGreater(cost, 0.08 * 100 * 3_800)
        self.assertLess(cost, 0.08 * 100 * 4_400)
        # unknown endpoints: half the Earth's circumference (worst case)
        far = estimate_action_cost(dict(a, to_spaceport="earth_nowhere"), c)
        self.assertAlmostEqual(far, 0.08 * 100 * math.pi * 6371.0, places=3)
        # an assembly with unknown mass is charged at the default 100 t
        asm = {"kind": "earth_surface_transfer", "from_spaceport": "earth_wallops", "to_spaceport": "earth_kourou",
               "assembly_id": "asm-1"}
        self.assertAlmostEqual(estimate_action_cost(asm, c), cost, places=6)
        c.assembly_masses["asm-1"] = 50.0
        self.assertAlmostEqual(estimate_action_cost(asm, c), cost / 2, places=6)

    def test_subscriptions_and_consortium(self):
        c = base_ctx()
        sub = {"kind": "subscribe_power_grid", "target_node": "leo_return", "provider_assembly_id": "asm-p",
               "max_kw": 100.0, "max_price_per_kwh": 0.5}
        # 100 kW * 8.64 h * $0.5/kWh per tick, for the 40-tick review horizon
        self.assertAlmostEqual(estimate_action_cost(sub, c), 100 * 8.64 * 0.5 * 40)
        self.assertEqual(estimate_action_cost(dict(sub, max_kw=0.0), c), 0.0)
        con = {"kind": "propose_consortium", "title": "x", "legs": [], "sponsor_bounty": 25_000.0}
        self.assertEqual(estimate_action_cost(con, c), 25_000.0)
        self.assertEqual(estimate_action_cost({"kind": "propose_consortium", "title": "x", "legs": []}, c), 0.0)


class FromCatalogTests(unittest.TestCase):
    def test_from_catalog_reads_market_parameters(self):
        cat = json.loads((FIXTURES / "catalog_tick426.json").read_text())
        snap = {"home_spaceport_id": "earth_wallops",
                "blueprints": {SUNSAT["id"]: SUNSAT},
                "assemblies": {"asm-9": {"blueprint_id": "bp-sunsat1"}}}
        c = CostContext.from_catalog(cat, snap)
        self.assertEqual(c.home_spaceport_id, "earth_wallops")
        self.assertIn("SunSat-1", c.blueprints)
        self.assertIn("earth_wallops", c.spaceports)
        self.assertAlmostEqual(c.bid_ask_spread, cat["economy"]["market"]["bid_ask_spread"])
        self.assertAlmostEqual(c.assembly_masses["asm-9"], 7.8)
        self.assertEqual(c.spot_prices["lox"], cat["spot_prices_earth"]["lox"])
        # tolerates an empty catalog
        empty = CostContext.from_catalog({}, None)
        self.assertEqual(empty.spot_prices, {})


if __name__ == "__main__":
    unittest.main()
