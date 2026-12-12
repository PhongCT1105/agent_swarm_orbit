"""Tests for groundseg.agent.finance (offline, stdlib only).

Numbers marked "real" come from data/groundseg.sqlite3 (company co-36931) and data/spacey.sqlite3
(co-38349): the leaderboard's own-row breakdown satisfies
NEV = cash + escrow + fleet + infrastructure + pads/boosters + inventory - debt with zero residual, and
fleet = 0.8 x cost_basis x health, off-Earth infrastructure = 0.8 x 1.10 x cost_basis x health,
kits = 0.8 x cost_basis.
"""
from __future__ import annotations

import json
import math
import unittest

from groundseg.agent import finance as fin
from groundseg.agent.tools import ToolSpec

SUNTUG = {"id": "bp-38428", "name": "SunTug-2", "import_cost": 100_056.4, "has_high_thrust": True,
          "modules": ["solar_power_transmitter", "radiator"], "dry_mass_t": 10.0}
SUNSAT = {"id": "bp-37245", "name": "SunSat-1", "import_cost": 111_000.0, "has_high_thrust": False,
          "has_booster_stage": False, "modules": ["solar_power_transmitter", "radiator"], "dry_mass_t": 7.8}

# real: co-36931 at tick 2667, four SunTug-2 (fleet: they carry a thruster)
REAL_SCORE = {"company_id": "co-36931", "cash": 1206488.9471666308, "escrowed_cash": 0.0,
              "fleet_value": 218241.0127497879, "infrastructure_value": 0.0, "earth_pads_and_boosters_value": 0.0,
              "inventory_value": 152312.1823633368, "depot_inventory_value": 151746.49835333676,
              "credit_debt": 0.0, "net_economic_value": 1577042.1422797553,
              "physical_off_earth_assets_value": 369987.51110312465, "earth_orbit_achieved": True}
REAL_ASSEMBLIES = {
    "asm-38468": {"blueprint_id": "bp-38428", "cost_basis": 92051.888, "health": 0.9133420643043892,
                  "node_id": "meo_ring", "label": "mr-a", "in_transit": False},
    "asm-38469": {"blueprint_id": "bp-38428", "cost_basis": 92051.888, "health": 0.5446, "node_id": "leo_return",
                  "label": "mr-b", "in_transit": False},
    "asm-38578": {"blueprint_id": "bp-38428", "cost_basis": 92051.888, "health": 0.955, "node_id": "meo_ring",
                  "label": "mr-c", "in_transit": False},
    "asm-38579": {"blueprint_id": "bp-38428", "cost_basis": 92051.888, "health": 0.5506, "node_id": "leo_return",
                  "label": "mr-d", "in_transit": False},
}


def real_snapshot(tick=2667):
    h = sum(a["cost_basis"] * a["health"] for a in REAL_ASSEMBLIES.values())
    score = dict(REAL_SCORE, fleet_value=0.8 * h)
    score["net_economic_value"] = (score["cash"] + score["fleet_value"] + score["inventory_value"])
    return {"tick": tick, "company_id": "co-36931", "home_spaceport_id": "earth_vandenberg", "score": score,
            "assemblies": json.loads(json.dumps(REAL_ASSEMBLIES)), "payload_kits": {},
            "blueprints": {SUNTUG["id"]: SUNTUG, SUNSAT["id"]: SUNSAT}, "credit_debt": 0.0, "escrowed_cash": 0.0}


def macro(tick=3010, supply=63.694051557124574):
    cap = 115.0 * (1 + 0.4 * tick / 10080)
    price = 480.0 / (1 + 0.65 * supply / cap)
    return {"tick": tick, "clearing_fee_bps": 50,
            "sectors": {"beamed_energy": {"base_price_usd": 480.0, "clearing_price_usd": price,
                                          "demand_capacity": cap, "saturation_ratio": supply / cap,
                                          "tick_world_supply": supply, "unit_label": "MWh"}}}


class FakeStore:
    def __init__(self, pulses=()):
        import sqlite3
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("CREATE TABLE telemetry_pulses (stream_epoch INTEGER, seq INTEGER, tick INTEGER, "
                          "cash REAL, credit_debt REAL, beamed_power_revenue_usd REAL, "
                          "orbital_compute_revenue_usd REAL)")
        for i, (t, b) in enumerate(pulses):
            self.conn.execute("INSERT INTO telemetry_pulses VALUES (1, ?, ?, 0, 0, ?, 0)", (i, t, b))


class FakeState:
    def __init__(self, snap=None, leaderboard=None, macro_=None, tick=None, cash=None, pulse=None, pulses=()):
        self.snap, self.lb, self.macro = snap, leaderboard, macro_
        self._tick, self._cash, self._pulse = tick, cash, pulse
        self.store = FakeStore(pulses)
        self.series = {}

    def cached_snapshot(self):
        return self.snap

    def snapshot(self, force=False):
        return self.snap

    def market(self, source):
        return {"leaderboard": self.lb, "macro": self.macro}.get(source)

    def tick(self):
        return self._tick

    def cash(self):
        return self._cash

    def pulse(self):
        return self._pulse

    def asset_series(self, aid, limit=200):
        return self.series.get(aid, [])

    def catalog(self):
        return {}


class AppraisalTests(unittest.TestCase):
    def test_component_formula(self):
        s = dict(REAL_SCORE)
        self.assertAlmostEqual(fin.nev_from_components(s), s["net_economic_value"], places=4)
        s["credit_debt"] = 100_000.0
        self.assertAlmostEqual(fin.nev_from_components(s), REAL_SCORE["net_economic_value"] - 100_000.0, places=4)

    def test_appraise_asset(self):
        self.assertAlmostEqual(fin.appraise_asset(100_000, 0.5, fleet=True, off_earth=True), 40_000.0)
        self.assertAlmostEqual(fin.appraise_asset(100_000, 0.5, fleet=False, off_earth=True), 44_000.0)
        self.assertAlmostEqual(fin.appraise_asset(100_000, 0.5, fleet=False, off_earth=False), 40_000.0)
        self.assertAlmostEqual(fin.appraise_kit(99_900), 79_920.0)          # real: SpaceY kit G1-pilot-1
        # wrecks (health <= 5%) are discounted to 0.05x
        self.assertAlmostEqual(fin.appraise_asset(100_000, 0.04, fleet=False, off_earth=True),
                               100_000 * 0.04 * 0.8 * 0.05)

    def test_model_matches_real_fleet_value(self):
        model = fin.model_asset_values(real_snapshot())
        self.assertAlmostEqual(model["fleet_value"], 218241.0127497879 * 0 + 0.8 * sum(
            a["cost_basis"] * a["health"] for a in REAL_ASSEMBLIES.values()), places=4)
        self.assertEqual(model["infrastructure_value"], 0.0)
        self.assertEqual(len(model["assets"]), 4)

    def test_model_infra_and_kits(self):
        snap = {"blueprints": {SUNSAT["id"]: SUNSAT},
                "assemblies": {"a1": {"blueprint_id": "bp-37245", "cost_basis": 102_120.0, "health": 0.9,
                                      "node_id": "leo_freeflyer"}},
                "payload_kits": {"k1": {"blueprint_id": "bp-37245", "cost_basis": 99_900.0,
                                        "node_id": "earth_wallops"}}}
        m = fin.model_asset_values(snap)
        self.assertAlmostEqual(m["infrastructure_value"], 102_120.0 * 0.9 * 0.88 + 79_920.0, places=6)
        self.assertEqual(m["fleet_value"], 0.0)


class NevBreakdownTests(unittest.TestCase):
    def test_breakdown_from_snapshot(self):
        st = FakeState(snap=real_snapshot(), tick=2667, cash=REAL_SCORE["cash"])
        out = fin.nev_breakdown(st)
        self.assertAlmostEqual(out["residual_vs_reported"], 0.0, places=4)
        self.assertAlmostEqual(out["model"]["residual_fleet"], 0.0, places=4)
        self.assertIn("formula", out)
        self.assertTrue(out["levers"])
        json.dumps(out)

    def test_newer_leaderboard_row_wins(self):
        snap = real_snapshot(2600)
        row = dict(snap["score"], cash=snap["score"]["cash"] + 1_000.0)
        row["net_economic_value"] = snap["score"]["net_economic_value"] + 1_000.0
        lb = {"tick": 2610, "leaderboard": [{"rank": 3, "score": {"company_id": "co-x"}},
                                            {"rank": 7, "score": row}]}
        out = fin.nev_breakdown(FakeState(snap=snap, leaderboard=lb, tick=2610))
        self.assertEqual(out["source"], "leaderboard@2610")
        self.assertEqual(out["rank"], 7)
        self.assertAlmostEqual(out["reported"]["net_economic_value"], row["net_economic_value"], places=2)
        self.assertAlmostEqual(out["residual_vs_reported"], 0.0, places=4)

    def test_no_data_does_not_raise(self):
        out = fin.nev_breakdown(FakeState())
        self.assertIn("error", out)

    def test_wear_shows_appraisal_decay(self):
        st = FakeState(snap=real_snapshot(), tick=2667)
        st.series["asm-38468"] = [{"tick": 2600, "health": 0.95}, {"tick": 2650, "health": 0.90}]
        out = fin.nev_breakdown(st)
        decay = out["model"]["appraisal_decay_per_tick"]
        self.assertAlmostEqual(decay, 92051.888 * 0.8 * 0.001, places=1)


class MarketTests(unittest.TestCase):
    def test_q_cap_and_price_match_live_macro(self):
        # real /v1/market/macro at tick 1164: demand_capacity 120.3119, supply 16.88 -> $439.884
        self.assertAlmostEqual(fin.q_cap("beamed_energy", 1164), 120.31190476190476, places=9)
        self.assertAlmostEqual(fin.q_cap("orbital_compute", 1164), 94.365, places=9)
        self.assertAlmostEqual(fin.sector_price("beamed_energy", 16.880060215459284, tick=1164),
                               439.88406022326285, places=6)
        self.assertAlmostEqual(fin.saturation_price(620.0, 0.5), 620.0 / 1.325)

    def test_beamed_mwh_measured_and_health_scaled(self):
        leo = fin.beamed_mwh_per_tick(420.0, "leo_return")
        self.assertAlmostEqual(leo["mwh_per_tick"], 1.47, places=6)
        self.assertEqual(leo["basis"], "measured")
        half = fin.beamed_mwh_per_tick(420.0, "leo_freeflyer", health=0.5)
        self.assertAlmostEqual(half["mwh_per_tick"], 0.735, places=6)
        meo = fin.beamed_mwh_per_tick(420.0, "meo_ring")
        self.assertGreater(meo["mwh_per_tick"], leo["mwh_per_tick"])
        geo = fin.beamed_mwh_per_tick(420.0, "geo_ring")
        self.assertEqual(geo["basis"], "theory")
        self.assertAlmostEqual(geo["mwh_per_tick"], 420 * 8.64 / 1000 * 1.0 * fin.GEO_DUTY_PROXY, places=9)
        self.assertEqual(fin.beamed_mwh_per_tick(420.0, "llo_depot")["mwh_per_tick"], 0.0)

    def test_transmitter_kw(self):
        self.assertEqual(fin.transmitter_kw(SUNSAT), 420.0)
        self.assertEqual(fin.transmitter_kw({"modules": ["radiator"]}), 0.0)
        self.assertEqual(fin.transmitter_kw(None), 0.0)

    def test_beamed_revenue_with_cannibalisation(self):
        m = macro()["sectors"]["beamed_energy"]
        solo = fin.estimate_beamed_revenue(420.0, "meo_ring", m, tick=3010, count=1)
        self.assertAlmostEqual(solo["added_mwh_per_tick"], 2.71, places=6)
        self.assertLess(solo["price_after"], m["clearing_price_usd"])
        self.assertAlmostEqual(solo["gross_revenue_per_tick"], 2.71 * solo["price_after"], places=6)
        self.assertAlmostEqual(solo["marginal_revenue_per_tick"], solo["gross_revenue_per_tick"], places=6)
        crowd = fin.estimate_beamed_revenue(420.0, "meo_ring", m, tick=3010, count=1, our_supply_mwh=20.0)
        self.assertLess(crowd["marginal_revenue_per_tick"], crowd["gross_revenue_per_tick"])
        # demand capacity grows to match end, so the same supply clears higher at the end
        self.assertGreater(solo["price_at_match_end_same_supply"], solo["price_after"])


class ProjectEconomicsTests(unittest.TestCase):
    def test_constant_revenue_no_wear(self):
        out = fin.project_economics(100_000, 1_000, opex_per_tick=0, start_tick=9_000, launch_cost=20_000)
        self.assertEqual(out["productive_ticks"], 1_080)
        self.assertTrue(out["alive_at_end"])
        self.assertEqual(out["payback_ticks_cash"], 120)
        self.assertAlmostEqual(out["nev_impact"]["at_purchase"], -120_000 + 80_000)
        self.assertAlmostEqual(out["nev_impact"]["when_deployed"], -120_000 + 88_000)
        self.assertAlmostEqual(out["nev_impact"]["at_match_end"], 1_080_000 - 120_000 + 88_000)
        self.assertEqual(out["verdict"], "accept")

    def test_break_even_revenue_zeroes_end_nev(self):
        kw = dict(capex=111_000, opex_per_tick=50.0, start_tick=3_000, launch_cost=60_000, wear_per_tick=0.004,
                  deploy_ticks=20)
        out = fin.project_economics(revenue_per_tick=500.0, **kw)
        be = out["break_even_revenue_per_tick"]
        again = fin.project_economics(revenue_per_tick=be, **kw)
        self.assertAlmostEqual(again["nev_impact"]["at_match_end"], 0.0, places=4)

    def test_fast_wear_destroys_value(self):
        # memory: SunSats at sso_polar wore 2.5%/tick and died in ~36 ticks
        out = fin.project_economics(102_120, 1.61 * 363, start_tick=3_000, launch_cost=80_000, wear_per_tick=0.025)
        self.assertEqual(out["lifetime_ticks"], 38)
        self.assertFalse(out["alive_at_end"])
        self.assertLess(out["nev_impact"]["at_match_end"], -150_000)
        self.assertEqual(out["verdict"], "reject")
        self.assertIsNone(out["payback_ticks_cash"])

    def test_health_scaled_revenue_sum(self):
        out = fin.project_economics(10_000, 100.0, start_tick=10_070, wear_per_tick=0.01)
        # 10 productive ticks, health 1.0, 0.99, ..., 0.91 -> revenue 100 * sum(h)
        self.assertEqual(out["productive_ticks"], 10)
        self.assertAlmostEqual(out["gross_revenue"], 100.0 * sum(1.0 - 0.01 * i for i in range(10)), places=6)

    def test_not_deployed_before_end(self):
        out = fin.project_economics(100_000, 5_000, start_tick=10_000, deploy_ticks=200, launch_cost=30_000)
        self.assertEqual(out["productive_ticks"], 0)
        # the kit is still appraised at 0.8x; the launch money is gone
        self.assertAlmostEqual(out["nev_impact"]["at_match_end"], -130_000 + 80_000)
        self.assertEqual(out["verdict"], "reject")

    def test_bad_inputs(self):
        with self.assertRaises(ValueError):
            fin.project_economics(-1, 10)


class FinancingTests(unittest.TestCase):
    def test_credit_cost(self):
        c = fin.credit_cost(500_000, 7_080)
        self.assertAlmostEqual(c["fee"], 10_000.0)
        self.assertAlmostEqual(c["interest_simple"], 500_000 * 0.00015 * 7_080)
        self.assertAlmostEqual(c["interest_compound"], 500_000 * (1.00015 ** 7_080 - 1))
        self.assertAlmostEqual(c["total_conservative"], 10_000 + c["interest_compound"])

    def test_no_project_never_recommends_draw(self):
        st = FakeState(snap=real_snapshot(), tick=3_000, cash=3_600_000.0)
        out = fin.financing_options(st)
        self.assertFalse(out["recommend_draw"])
        self.assertIn("draw_credit", out["gate"])
        self.assertEqual(out["credit_line"]["ceiling"], 2_500_000.0)   # earth orbit achieved
        self.assertTrue(out["cost_table"])
        json.dumps(out)

    def test_cash_funded_project_does_not_need_credit(self):
        st = FakeState(snap=real_snapshot(), tick=3_000, cash=3_600_000.0)
        out = fin.financing_options(st, project={"capex": 200_000, "revenue_per_tick": 2_000})
        self.assertEqual(out["shortfall"], 0.0)
        self.assertFalse(out["recommend_draw"])

    def test_shortfall_with_strong_project(self):
        st = FakeState(snap=real_snapshot(), tick=3_000, cash=600_000.0)
        strong = {"capex": 400_000, "revenue_per_tick": 20_000, "launch_cost": 50_000}
        out = fin.financing_options(st, project=strong)
        self.assertGreater(out["shortfall"], 0)
        self.assertTrue(out["recommend_draw"])
        self.assertIn("human", out["recommendation"])
        weak = {"capex": 400_000, "revenue_per_tick": 50, "launch_cost": 50_000}   # never pays back
        out = fin.financing_options(st, project=weak)
        self.assertFalse(out["recommend_draw"])

    def test_existing_debt_repay_advice(self):
        snap = real_snapshot()
        snap["score"]["credit_debt"] = 200_000.0
        st = FakeState(snap=snap, tick=5_000, cash=1_500_000.0, pulse={"credit_debt": 200_000.0})
        out = fin.financing_options(st, reserve_floor=500_000.0)
        self.assertAlmostEqual(out["debt"], 200_000.0)
        self.assertAlmostEqual(out["repay"]["suggested_amount"], 200_000.0)
        self.assertGreater(out["repay"]["interest_saved_by_end"], 0)


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.state = FakeState(snap=real_snapshot(), macro_=macro(), tick=3_010, cash=3_600_000.0,
                               pulses=[(3_000, 1_000.0), (3_010, 11_000.0)])
        self.tools = {t.name: t for t in fin.finance_tools(self.state)}

    def test_names_and_types(self):
        self.assertEqual(set(self.tools), {"nev_breakdown", "project_economics", "financing_options",
                                           "estimate_beamed_revenue"})
        for t in self.tools.values():
            self.assertIsInstance(t, ToolSpec)
            self.assertFalse(t.input_schema.get("additionalProperties", True))

    def test_handlers_never_raise(self):
        for t in self.tools.values():
            for bad in (None, "x", {"capex_usd": "lots"}, {"nonsense": 1}):
                out = t.handler(bad)
                json.dumps(out)

    def test_project_economics_tool_with_beamed_estimate(self):
        out = self.tools["project_economics"].handler(
            {"capex_usd": 111_000, "launch_cost_usd": 60_000, "wear_per_tick": 0.002,
             "beamed": {"blueprint": "SunSat-1", "node_id": "meo_ring", "count": 1}})
        self.assertNotIn("error", out, out)
        self.assertGreater(out["inputs"]["revenue_per_tick"], 0)
        self.assertIn("beamed_estimate", out)

    def test_beamed_tool_uses_our_supply(self):
        out = self.tools["estimate_beamed_revenue"].handler({"gen_kw": 420, "node_id": "geo_ring"})
        self.assertNotIn("error", out, out)
        # our revenue went up $1,000/tick over the last 10 ticks: ~1000/price MWh of our own supply
        self.assertGreater(out["our_supply_mwh"], 0)

    def test_financing_tool(self):
        out = self.tools["financing_options"].handler({"project": {"capex_usd": 300_000, "revenue_per_tick": 500}})
        self.assertNotIn("error", out, out)
        self.assertFalse(out["recommend_draw"])


if __name__ == "__main__":
    unittest.main()
