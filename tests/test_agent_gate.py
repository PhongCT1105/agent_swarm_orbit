"""Tests for the agent action schema, cost estimator and policy gate (offline)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from groundseg.agent.costs import CostContext, estimate_action_cost, estimate_batch_cost
from groundseg.agent.gate import GateConfig, GateContext, GateVerdict, PolicyGate
from groundseg.agent.schema import ActionSchema

FIXTURES = Path(__file__).resolve().parent / "fixtures"

SUNSAT = {"id": "bp-sunsat1", "name": "SunSat-1", "import_cost": 111_000.0, "dry_mass_t": 12.0}


def load_schema() -> ActionSchema:
    return ActionSchema.from_server(json.loads((FIXTURES / "schema_v18.json").read_text()))


def make_costs() -> CostContext:
    catalog = json.loads((FIXTURES / "catalog_tick426.json").read_text())
    return CostContext(
        spot_prices=dict(catalog["spot_prices_earth"]),
        blueprints={SUNSAT["id"]: SUNSAT, SUNSAT["name"]: SUNSAT},
    )


def make_ctx(**kw) -> GateContext:
    base = dict(
        cash=10_000_000.0,
        cycle_spent=0.0,
        hour_spent=0.0,
        test_spent=0.0,
        kit_blueprints={},
        pair_history_ticks={},
        losing_pairs=set(),
    )
    base.update(kw)
    return GateContext(**base)


def spot_buy(tonnes: float, commodity: str = "lox") -> dict:
    return {"kind": "spot_trade", "commodity": commodity, "delta_tonnes": tonnes, "node_id": "earth"}


def buy_order(total: float) -> dict:
    """A P2P buy order whose estimated cost is exactly `total`."""
    return {"kind": "post_market_order", "commodity": "lox", "limit_price": 1.0, "quantity": total,
            "node_id": "earth", "side": "buy"}


SET_POLICY = {"kind": "set_policy", "assembly_id": "asm-1", "duty_cycle": 0.5}


def launch(kits: list[str], dest: str) -> dict:
    return {"kind": "launch_transit", "assembly_id": "asm-lifter", "destination_node": dest,
            "kits": kits, "tof_hours": 5.0, "launch_azimuth_deg": 90.0}


class GateTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.schema = load_schema()
        self.costs = make_costs()
        self.config = GateConfig(stop_file=Path(self.tmp.name) / "STOP")
        self.gate = PolicyGate(self.config, self.schema, self.costs)


class SchemaTests(GateTestBase):
    def test_validate_rejects_malformed(self):
        self.assertIn("repair_assembly", self.schema.kinds)
        self.assertTrue(self.schema.validate({"kind": "teleport_assembly", "assembly_id": "asm-1"}))
        self.assertTrue(self.schema.validate({"kind": "repair_assembly"}))
        self.assertTrue(self.schema.validate("repair asm-1"))
        self.assertTrue(self.schema.validate({"assembly_id": "asm-1"}))
        ok = {"kind": "repair_assembly", "assembly_id": "asm-1"}
        self.assertEqual(self.schema.validate(ok), [])
        self.assertTrue(self.schema.validate_batch([ok] * 65))
        self.assertTrue(self.schema.validate_batch([]))
        self.assertTrue(self.schema.validate_batch(ok))
        self.assertTrue(self.schema.validate_batch([ok, 42]))
        self.assertEqual(self.schema.validate_batch([ok] * 64), [])
        # the gate surfaces the schema errors as reasons
        v = self.gate.check([ok, {"kind": "nope"}], make_ctx())
        self.assertFalse(v.approved)
        self.assertTrue(v.reasons)

    def test_describe_returns_raw_entries(self):
        entries = self.schema.describe(["repair_assembly", "nope"])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["kind"], "repair_assembly")
        self.assertIn("required", entries[0])


class CostTests(GateTestBase):
    def test_spot_trade_cost(self):
        # ask (1.07x mid) x exp AMM impact: 140.4 * 1.07 * (e^0.026 - 1) / 0.00026
        self.assertAlmostEqual(estimate_action_cost(spot_buy(100), self.costs), 15_219.80, places=2)
        self.assertEqual(estimate_action_cost(spot_buy(-100), self.costs), 0.0)
        self.assertEqual(estimate_action_cost(spot_buy(10, "unobtainium"), self.costs), 1_000_000.0)

    def test_build_assembly_cost_uses_import_cost(self):
        for bp in ("bp-sunsat1", "SunSat-1"):
            a = {"kind": "build_assembly", "blueprint_id": bp, "node_id": "earth_kourou"}
            self.assertEqual(estimate_action_cost(a, self.costs), 111_000.0)
        unknown = {"kind": "build_assembly", "blueprint_id": "bp-ghost", "node_id": "earth_kourou"}
        self.assertEqual(estimate_action_cost(unknown, self.costs), 1_000_000.0)

    def test_other_cost_rules(self):
        c = self.costs
        self.assertAlmostEqual(estimate_action_cost(buy_order(5_000), c), 5_025.0)  # + 50 bps clearing fee
        sell = dict(buy_order(5_000), side="sell")
        self.assertEqual(estimate_action_cost(sell, c), 0.0)
        fuel = {"kind": "buy_depot_fuel", "spacecraft_id": "asm-1", "depot_assembly_id": "asm-d",
                "propellant": {"lox": 10, "lh2": 2}, "max_unit_price": 500.0}
        self.assertEqual(estimate_action_cost(fuel, c), 6_000.0)
        p2p = {"kind": "propose_p2p_contract", "counterparty_id": "co-x", "terms": {}, "payment": 7_500.0,
               "duration_ticks": 10}
        self.assertEqual(estimate_action_cost(p2p, c), 7_500.0)
        rfp = {"kind": "submit_rfp_bid", "rfp_id": "rfp-1", "ask_payout": 200_000.0}
        self.assertAlmostEqual(estimate_action_cost(rfp, c), 20_000.0)
        yard = {"kind": "commission_shipyard_build", "shipyard_assembly_id": "asm-y", "blueprint_id": "SunSat-1",
                "max_fee_per_t": 1_000.0}
        self.assertEqual(estimate_action_cost(yard, c), 12_000.0)
        self.assertEqual(estimate_action_cost({"kind": "build_earth_pad", "spaceport_id": "earth_kourou"}, c),
                         650_000.0)
        self.assertEqual(estimate_action_cost({"kind": "repair_assembly", "assembly_id": "asm-1"}, c), 25_000.0)
        self.assertEqual(estimate_action_cost(SET_POLICY, c), 0.0)
        self.assertAlmostEqual(estimate_batch_cost([spot_buy(100), SET_POLICY, rfp], c), 35_219.80, places=2)


class GateTests(GateTestBase):
    def test_reserve_floor(self):
        ctx = make_ctx(cash=700_000.0)
        v = self.gate.check([buy_order(250_000)], ctx)
        self.assertFalse(v.approved)
        self.assertAlmostEqual(v.est_cost, 251_250.0)  # + 50 bps fee
        self.assertTrue(any("reserve" in r for r in v.reasons), v.reasons)
        v = self.gate.check([buy_order(150_000)], ctx)
        self.assertTrue(v.approved, v.reasons)

    def test_cycle_and_hour_caps(self):
        v = self.gate.check([buy_order(150_000)], make_ctx(cycle_spent=350_000.0))
        self.assertFalse(v.approved)
        self.assertTrue(any("cycle" in r for r in v.reasons), v.reasons)
        v = self.gate.check([buy_order(150_000)], make_ctx(hour_spent=500_000.0))
        self.assertFalse(v.approved)
        self.assertTrue(any("hour" in r for r in v.reasons), v.reasons)

    def test_draw_credit_blocked(self):
        v = self.gate.check([{"kind": "draw_credit", "amount": 1.0}], make_ctx())
        self.assertFalse(v.approved)
        self.assertTrue(any("draw_credit" in r for r in v.reasons), v.reasons)

    def test_unknown_cash_rejects_spend(self):
        v = self.gate.check([spot_buy(100)], make_ctx(cash=None))
        self.assertFalse(v.approved)
        self.assertTrue(any("cash unknown" in r for r in v.reasons), v.reasons)
        v = self.gate.check([SET_POLICY], make_ctx(cash=None))
        self.assertTrue(v.approved, v.reasons)

    def test_stop_file_blocks_everything(self):
        self.config.stop_file.write_text("stop")
        self.assertTrue(self.gate.stopped())
        v = self.gate.check([SET_POLICY], make_ctx())
        self.assertFalse(v.approved)
        self.assertTrue(any("kill switch" in r for r in v.reasons), v.reasons)
        v = self.gate.check_test_stand("autonomy", make_ctx())
        self.assertFalse(v.approved)

    def test_pilot_rule(self):
        kits = {"kit-a": "SunSat-1", "kit-b": "SunSat-1", "kit-c": "SunSat-1"}
        v = self.gate.check([launch(["kit-a", "kit-b", "kit-c"], "geo_ring")], make_ctx(kit_blueprints=kits))
        self.assertFalse(v.approved)
        self.assertTrue(any("pilot rule" in r for r in v.reasons), v.reasons)
        v = self.gate.check([launch(["kit-a"], "geo_ring")], make_ctx(kit_blueprints=kits))
        self.assertTrue(v.approved, v.reasons)
        hist = {("SunSat-1", "geo_ring"): 12}
        v = self.gate.check([launch(["kit-a", "kit-b", "kit-c"], "geo_ring")],
                            make_ctx(kit_blueprints=kits, pair_history_ticks=hist))
        self.assertTrue(v.approved, v.reasons)

    def test_losing_pair_needs_evidence(self):
        ctx = make_ctx(kit_blueprints={"kit-a": "SunSat-1"}, losing_pairs={("SunSat-1", "sso_polar")})
        v = self.gate.check([launch(["kit-a"], "sso_polar")], ctx)
        self.assertFalse(v.approved)
        self.assertTrue(any("losing" in r for r in v.reasons), v.reasons)
        v = self.gate.check([launch(["kit-a"], "sso_polar")], ctx,
                            rationale="NEW EVIDENCE: rival exited sso_polar, prices up 40%")
        self.assertTrue(v.approved, v.reasons)

    def test_flags_irreversible(self):
        v = self.gate.check([{"kind": "scrap_assembly", "assembly_id": "asm-1"}], make_ctx())
        self.assertTrue(v.approved, v.reasons)
        self.assertIn("scrap_assembly", v.flags)

    def test_test_stand_budget(self):
        v = self.gate.check_test_stand("autonomy", make_ctx(test_spent=4_500.0))
        self.assertFalse(v.approved)
        self.assertEqual(v.est_cost, 750.0)
        self.assertTrue(any("test" in r for r in v.reasons), v.reasons)
        v = self.gate.check_test_stand("autonomy", make_ctx(test_spent=0.0))
        self.assertTrue(v.approved, v.reasons)
        v = self.gate.check_test_stand("flight", make_ctx(test_spent=0.0))
        self.assertTrue(v.approved, v.reasons)
        self.assertEqual(v.est_cost, 2_000.0)

    def test_verdict_to_dict(self):
        v = self.gate.check([SET_POLICY], make_ctx())
        self.assertIsInstance(v, GateVerdict)
        d = v.to_dict()
        self.assertEqual(set(d), {"approved", "est_cost", "reasons", "flags"})
        json.dumps(d)


if __name__ == "__main__":
    unittest.main()
