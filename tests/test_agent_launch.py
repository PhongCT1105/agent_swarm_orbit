"""Launch planner (groundseg.agent.launch): offline, temp Store + fake client, never sends."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from groundseg.db import Store
from groundseg.agent.state import GameState
from groundseg.agent.launch import LaunchPlan, LaunchPlanner, launch_tools

FIXTURES = Path(__file__).parent / "fixtures"
CATALOG = json.loads((FIXTURES / "catalog_tick426.json").read_text())
NOW = 400
SP = "earth_vandenberg"

HEAVY = {"name": "Heavy-A", "cargo_capacity_t": 30.0, "propellant_capacity_t": 870.0, "import_cost": 334951.2,
         "stages": [{"propellant": "methalox", "propellant_mass_t": 650.0, "reusable": True},
                    {"propellant": "hydrolox", "propellant_mass_t": 220.0, "reusable": False}]}
STARTER = {"name": "Starter Lifter Mk-I", "cargo_capacity_t": 13.5, "propellant_capacity_t": 520.0,
           "import_cost": 199088.9,
           "stages": [{"propellant": "methalox", "propellant_mass_t": 410.0, "reusable": True},
                      {"propellant": "hydrolox", "propellant_mass_t": 110.0, "reusable": False}]}
SUNSAT = {"name": "SunSat-1", "cargo_capacity_t": 18.0, "propellant_capacity_t": 18.0, "import_cost": 111000.0,
          "stages": []}

RECEIPTS = [
    (100, True, "built 'heavy-2' (asm-100) at earth_vandenberg for $300000", "asm-100"),
    (100, True, "bought 400.00t lox at earth_vandenberg for $60000 ($150/t)", None),
    (100, True, "bought 100.00t lch4 at earth_vandenberg for $30000 ($300/t)", None),
    (100, True, "bought 8.00t silicon at earth_vandenberg for $14000 ($1750/t)", None),
    (101, True, "packed payload kit 'k1' (kit-1, blueprint SunSat-1, 7.8t) at earth_vandenberg for $102120", "kit-1"),
    (101, True, "packed payload kit 'k2' (kit-2, blueprint SunSat-1, 7.8t) at earth_vandenberg for $102120", "kit-2"),
    (101, True, "packed payload kit 'k3' (kit-3, blueprint SunSat-1, 7.8t) at earth_vandenberg for $102120", "kit-3"),
    (105, False, "WEATHER SCRUB at 'earth_vandenberg' (Vandenberg Space Force Base): wind_shear=36.4 m/s, "
                 "lightning_risk=20%, next_clear_eta=3 ticks — hold for clear weather", None),
    (110, True, "ORBIT ACHIEVED (flt-1): Orbit achieved at T+403.0s: 152.8 x 179.4 km (Max-Q 36.4 kPa, peak 5.6g, "
                "Δv 8677 m/s) | az=115.0°, inc=41.9°->28.5° (plane-change Δv=1810 m/s, 23.03t) | payload 23.4t, "
                "fuel rem 20.1t", "trn-1"),
    (112, True, "deployed kit kit-1 as 'a' (asm-201) at leo_freeflyer", "asm-201"),
    (112, True, "deployed kit kit-2 as 'b' (asm-202) at leo_freeflyer", "asm-202"),
    (112, True, "deployed kit kit-3 as 'c' (asm-203) at leo_freeflyer", "asm-203"),
    (150, True, "packed payload kit 'k7' (kit-7, blueprint SunSat-1, 7.8t) at earth_vandenberg for $102120", "kit-7"),
    (200, True, "bought 500.00t lox at earth_vandenberg for $75000 ($150/t)", None),
    (210, False, "LAUNCH FAILURE (flt-2): vehicle lost at T+61.0s (RUD) | payload 7.8t", None),
    (300, True, "packed payload kit 'k4' (kit-4, blueprint SunSat-1, 7.8t) at earth_vandenberg for $102120", "kit-4"),
    (300, True, "packed payload kit 'k5' (kit-5, blueprint SunSat-1, 7.8t) at earth_vandenberg for $102120", "kit-5"),
    (300, True, "packed payload kit 'big' (kit-6, blueprint MicroFab-1, 25.0t) at earth_vandenberg for $90000", "kit-6"),
    (301, True, "packed payload kit 'kk' (kit-8, blueprint SunSat-1, 7.8t) at earth_kourou for $102120", "kit-8"),
]


def make_snapshot(with_heavy: bool = True) -> dict:
    asms = {}
    if with_heavy:
        asms["asm-300"] = {"assembly_id": "asm-300", "id": "asm-300", "label": "heavy-5", "blueprint_id": "bp-heavy",
                           "node_id": SP, "in_transit": False, "fuel_lox_t": 100.0, "fuel_lch4_t": 0.0,
                           "fuel_lh2_t": 0.0, "fuel_rp1_t": 0.0, "fuel_xenon_t": 0.0}
    return {"tick": NOW, "assemblies": asms,
            "blueprints": {"bp-heavy": HEAVY, "bp_starter_lifter_mk1": STARTER, "bp-37245": SUNSAT},
            "inventories": {SP: {}}, "payload_kits": {}}


class FakeClient:
    """Records any attribute access other than the two free/metered reads; never sends."""

    def __init__(self, catalog: dict):
        self._catalog = catalog
        self.calls: list[str] = []

    def telemetry_compact(self) -> dict:
        self.calls.append("telemetry_compact")
        return {}

    def catalog(self) -> dict:
        self.calls.append("catalog")
        return self._catalog

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        self.calls.append(name)
        raise AssertionError(f"planner touched client.{name}")


class LaunchTestBase(unittest.TestCase):
    clearance = "clear"
    eta = 0
    with_heavy = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "gs.sqlite3")
        self.catalog = copy.deepcopy(CATALOG)
        self.client = FakeClient(self.catalog)
        packets = []
        seq = 0
        for tick, ok, summary, created in RECEIPTS:
            seq += 1
            packets.append({"seq": seq, "tick": tick, "kind": "action_receipt",
                            "data": {"ok": ok, "summary": summary, "created_id": created, "tick": tick}})
        seq += 1
        packets.append({"seq": seq, "tick": NOW, "kind": "telemetry_pulse",
                        "data": {"tick": NOW, "cash": 5_000_000.0, "assemblies": [],
                                 "home_weather": {"clearance": self.clearance, "next_clear_eta_ticks": self.eta,
                                                  "wind_shear_ms": 31.8 if self.clearance != "clear" else 6.0,
                                                  "spaceport_id": SP}}})
        self.store.ingest(1, packets)
        # kit-7 went up on the failed flight at tick 210 (queued launch_transit in the outbox)
        self.store.outbox_put("launch-k7", 205, "launch k7",
                              [{"kind": "launch_transit", "assembly_id": "asm-150", "destination_node": "sso_polar",
                                "launch_azimuth_deg": 189.3, "kits": ["kit-7"], "weather_override": False}], "pending")
        self.store.outbox_update("launch-k7", "queued", 200, {"ok": True})
        self.store.snapshot("state_snapshots", NOW, "telemetry_compact", make_snapshot(self.with_heavy))
        self.store.snapshot("state_snapshots", NOW, "catalog", self.catalog)
        self.state = GameState(self.store, self.client)
        self.planner = LaunchPlanner(self.state)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()


class KitsTest(LaunchTestBase):
    def test_stowed_kits_by_id_and_label(self):
        kits = self.planner.kits()
        self.assertEqual(kits["kit-4"], {"id": "kit-4", "label": "k4", "blueprint": "SunSat-1", "mass_t": 7.8,
                                         "node": SP})
        self.assertEqual(kits["k4"], kits["kit-4"])
        self.assertEqual(kits["big"]["mass_t"], 25.0)
        self.assertEqual(kits["kit-8"]["node"], "earth_kourou")

    def test_deployed_kits_excluded(self):
        kits = self.planner.kits()
        for k in ("kit-1", "kit-2", "kit-3", "k1", "k2", "k3"):
            self.assertNotIn(k, kits)

    def test_launched_kits_excluded(self):
        kits = self.planner.kits()
        self.assertNotIn("kit-7", kits)
        self.assertNotIn("k7", kits)


class HistoryTest(LaunchTestBase):
    def test_counts_and_rate(self):
        h = self.planner.history()
        self.assertEqual(h["launches"], 2)
        self.assertEqual(h["successes"], 1)
        self.assertEqual(h["scrubs"], 1)
        self.assertAlmostEqual(h["success_rate"], 0.5)

    def test_cost_per_tonne(self):
        h = self.planner.history()
        # first launch: build 300000 + fuel 90000 (silicon excluded) over 23.4 t
        self.assertAlmostEqual(h["avg_cost_per_t"], 390000.0 / 23.4, places=1)

    def test_by_destination(self):
        h = self.planner.history()
        ff = h["by_destination"]["leo_freeflyer"]
        self.assertEqual(ff["launches"], 1)
        self.assertEqual(ff["successes"], 1)
        self.assertAlmostEqual(ff["success_rate"], 1.0)
        self.assertAlmostEqual(ff["payload_t"], 23.4)

    def test_destination_from_flights_table(self):
        self.store.conn.execute("INSERT INTO flights VALUES(?,?,?,?,?,?,?,?,?)",
                                ("flt-2", 210, "asm-150", "ascent", "failure", "RUD", SP, "sso_polar", "{}"))
        h = LaunchPlanner(self.state).history()
        self.assertEqual(h["by_destination"]["sso_polar"]["launches"], 1)
        self.assertEqual(h["by_destination"]["sso_polar"]["successes"], 0)

    def test_empty_history(self):
        self.store.conn.execute("DELETE FROM action_receipts")
        h = self.planner.history()
        self.assertEqual(h["launches"], 0)
        self.assertIsNone(h["avg_cost_per_t"])
        self.assertIsNone(h["success_rate"])


class WindowTest(LaunchTestBase):
    def test_clear_is_go(self):
        w = self.planner.window()
        self.assertEqual(w["clearance"], "clear")
        self.assertTrue(w["go"])


class CautionWindowTest(LaunchTestBase):
    clearance = "caution"
    eta = 3

    def test_not_go(self):
        w = self.planner.window()
        self.assertFalse(w["go"])
        self.assertEqual(w["next_clear_eta_ticks"], 3)
        self.assertAlmostEqual(w["wind_shear_ms"], 31.8)

    def test_plan_warns_weather_with_eta(self):
        p = self.planner.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-300")
        self.assertTrue(p.ok, p.problems)  # weather is a note, not a blocker
        self.assertTrue(any("weather" in n.lower() and "3" in n for n in p.notes), p.notes)
        launch = [a for a in p.actions if a["kind"] == "launch_transit"][0]
        self.assertIs(launch["weather_override"], False)


class PlanTest(LaunchTestBase):
    def plan(self, *a, **kw) -> LaunchPlan:
        return self.planner.plan(*a, **kw)

    def test_existing_vehicle_full_batch(self):
        p = self.plan("leo_freeflyer", ["kit-4", "k5"], vehicle_assembly_id="asm-300")
        self.assertTrue(p.ok, p.problems)
        kinds = [a["kind"] for a in p.actions]
        self.assertNotIn("build_assembly", kinds)
        self.assertEqual(kinds[-1], "launch_transit")
        self.assertEqual(kinds[-2], "refuel_assembly")
        self.assertTrue(all(k == "spot_trade" for k in kinds[:-2]))
        launch = p.actions[-1]
        self.assertEqual(launch["assembly_id"], "asm-300")
        self.assertEqual(launch["destination_node"], "leo_freeflyer")
        self.assertEqual(launch["kits"], ["kit-4", "kit-5"])
        self.assertIs(launch["weather_override"], False)
        self.assertAlmostEqual(p.payload_t, 15.6)
        self.assertEqual(p.vehicle, "asm-300")
        self.assertEqual(p.destination, "leo_freeflyer")

    def test_azimuth_in_corridor(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-300")
        self.assertIsNotNone(p.azimuth_deg)
        self.assertTrue(115.0 <= p.azimuth_deg <= 205.0)
        self.assertEqual(p.actions[-1]["launch_azimuth_deg"], p.azimuth_deg)

    def test_fuel_buys_split_at_500(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-300")
        buys = [a for a in p.actions if a["kind"] == "spot_trade"]
        lox = [b for b in buys if b["commodity"] == "lox"]
        self.assertGreaterEqual(len(lox), 2)
        for b in buys:
            self.assertLessEqual(b["delta_tonnes"], 500.0)
            self.assertGreater(b["delta_tonnes"], 0.0)
            self.assertEqual(b["node_id"], SP)
        need_lox = (650 * 0.78 + 220 * 0.857) * 1.01
        self.assertAlmostEqual(sum(b["delta_tonnes"] for b in lox), need_lox - 100.0, delta=0.05)
        self.assertEqual({b["commodity"] for b in buys}, {"lox", "lch4", "lh2"})
        refuel = [a for a in p.actions if a["kind"] == "refuel_assembly"][0]
        self.assertEqual(refuel["assembly_id"], "asm-300")
        self.assertGreater(refuel["lox_tonnes"], 0)
        self.assertGreater(refuel["lch4_tonnes"], 0)
        self.assertGreater(refuel["lh2_tonnes"], 0)

    def test_est_cost_uses_spot_prices(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-300")
        prices = CATALOG["spot_prices_earth"]
        expect = sum(prices[b["commodity"]] * b["delta_tonnes"] for b in p.actions if b["kind"] == "spot_trade")
        self.assertAlmostEqual(p.est_cost, expect, delta=1.0)

    def test_inventory_on_pad_reduces_buys(self):
        snap = make_snapshot()
        snap["inventories"][SP] = {"lch4": 200.0}
        self.store.snapshot("state_snapshots", NOW, "telemetry_compact", snap)
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-300")
        self.assertNotIn("lch4", {a["commodity"] for a in p.actions if a["kind"] == "spot_trade"})
        refuel = [a for a in p.actions if a["kind"] == "refuel_assembly"][0]
        self.assertGreater(refuel["lch4_tonnes"], 0)

    def test_followups_deploy_each_kit(self):
        p = self.plan("leo_freeflyer", ["kit-4", "k5"], vehicle_assembly_id="asm-300")
        self.assertEqual([f["kind"] for f in p.followups], ["deploy_kit", "deploy_kit"])
        self.assertEqual([f["kit_id"] for f in p.followups], ["kit-4", "kit-5"])
        self.assertFalse(any(a["kind"] == "deploy_kit" for a in p.actions))

    def test_overweight_problem(self):
        p = self.plan("leo_freeflyer", ["kit-4", "kit-5", "kit-6"], vehicle_assembly_id="asm-300")
        self.assertFalse(p.ok)
        self.assertTrue(any("40.6" in s and "30" in s for s in p.problems), p.problems)

    def test_unknown_kit_problem(self):
        p = self.plan("leo_freeflyer", ["kit-4", "kit-999"], vehicle_assembly_id="asm-300")
        self.assertFalse(p.ok)
        self.assertTrue(any("kit-999" in s for s in p.problems), p.problems)

    def test_deployed_kit_is_unknown(self):
        p = self.plan("leo_freeflyer", ["kit-1"], vehicle_assembly_id="asm-300")
        self.assertFalse(p.ok)
        self.assertTrue(any("kit-1" in s for s in p.problems), p.problems)

    def test_kit_not_at_spaceport_problem(self):
        p = self.plan("leo_freeflyer", ["kit-8"], vehicle_assembly_id="asm-300")
        self.assertFalse(p.ok)
        self.assertTrue(any("earth_kourou" in s for s in p.problems), p.problems)

    def test_unknown_vehicle_problem(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-nope")
        self.assertFalse(p.ok)
        self.assertTrue(any("asm-nope" in s for s in p.problems), p.problems)

    def test_vehicle_by_label(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="heavy-5")
        self.assertTrue(p.ok, p.problems)
        self.assertEqual(p.actions[-1]["assembly_id"], "asm-300")

    def test_blueprint_reuses_existing_assembly(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_blueprint="Heavy-A")
        self.assertTrue(p.ok, p.problems)
        self.assertNotIn("build_assembly", [a["kind"] for a in p.actions])
        self.assertEqual(p.actions[-1]["assembly_id"], "asm-300")

    def test_no_vehicle_args_picks_pad_vehicle(self):
        p = self.plan("leo_freeflyer", ["kit-4"])
        self.assertTrue(p.ok, p.problems)
        self.assertEqual(p.actions[-1]["assembly_id"], "asm-300")

    def test_build_new_vehicle(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_blueprint="Starter Lifter Mk-I")
        self.assertTrue(p.ok, p.problems)
        build = p.actions[0]
        self.assertEqual(build["kind"], "build_assembly")
        self.assertEqual(build["blueprint_id"], "bp_starter_lifter_mk1")
        self.assertEqual(build["node_id"], SP)
        self.assertFalse(build.get("packed", False))
        ref = build["label"]
        self.assertEqual(p.actions[-1]["assembly_id"], ref)
        refuel = [a for a in p.actions if a["kind"] == "refuel_assembly"][0]
        self.assertEqual(refuel["assembly_id"], ref)
        # empty tanks assumed: buys cover the whole requirement
        lox = sum(a["delta_tonnes"] for a in p.actions if a["kind"] == "spot_trade" and a["commodity"] == "lox")
        self.assertAlmostEqual(lox, (410 * 0.78 + 110 * 0.857) * 1.01, delta=0.05)
        # build cost at Vandenberg's manufacturing multiplier is included
        self.assertGreater(p.est_cost, 199088.9 * 0.92)

    def test_unknown_blueprint_problem(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_blueprint="Nope-9")
        self.assertFalse(p.ok)
        self.assertTrue(any("Nope-9" in s for s in p.problems), p.problems)

    def test_overweight_on_small_vehicle(self):
        p = self.plan("leo_freeflyer", ["kit-4", "kit-5"], vehicle_blueprint="Starter Lifter Mk-I")
        self.assertFalse(p.ok)
        self.assertTrue(any("15.6" in s and "13.5" in s for s in p.problems), p.problems)

    def test_azimuth_failure_is_problem(self):
        p = self.plan("leo_freeflyer", [], vehicle_assembly_id="asm-300", spaceport="earth_nowhere")
        self.assertFalse(p.ok)
        self.assertIsNone(p.azimuth_deg)
        self.assertTrue(any("earth_nowhere" in s for s in p.problems), p.problems)

    def test_debris_and_history_notes(self):
        p = self.plan("sso_polar", ["kit-4"], vehicle_assembly_id="asm-300")
        self.assertTrue(any("debris risk" in n for n in p.notes), p.notes)
        p2 = self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-300")
        self.assertFalse(any("debris risk" in n for n in p2.notes), p2.notes)
        self.assertTrue(any("history" in n.lower() and "leo_freeflyer" in n for n in p2.notes), p2.notes)

    def test_to_dict_json(self):
        p = self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-300")
        d = p.to_dict()
        json.dumps(d)
        for key in ("ok", "problems", "actions", "followups", "est_cost", "payload_t", "vehicle", "destination",
                    "azimuth_deg", "weather", "notes"):
            self.assertIn(key, d)

    def test_never_sends(self):
        self.plan("leo_freeflyer", ["kit-4"], vehicle_assembly_id="asm-300")
        self.plan("leo_freeflyer", ["kit-4"], vehicle_blueprint="Starter Lifter Mk-I")
        self.planner.history()
        self.planner.window()
        self.assertEqual([c for c in self.client.calls if c not in ("telemetry_compact", "catalog")], [])
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)


class NoPadVehicleTest(LaunchTestBase):
    with_heavy = False

    def test_no_vehicle_problem(self):
        p = self.planner.plan("leo_freeflyer", ["kit-4"])
        self.assertFalse(p.ok)
        self.assertTrue(any("vehicle" in s.lower() for s in p.problems), p.problems)
        self.assertNotIn("launch_transit", [a["kind"] for a in p.actions])


class ToolsTest(LaunchTestBase):
    def tools(self):
        return {t.name: t for t in launch_tools(self.planner)}

    def test_names_and_schemas(self):
        tools = self.tools()
        self.assertEqual(set(tools), {"plan_launch", "launch_history", "launch_window"})
        for t in tools.values():
            self.assertEqual(t.input_schema["type"], "object")
            self.assertIs(t.input_schema.get("additionalProperties"), False)
        self.assertIn("destination", tools["plan_launch"].input_schema["required"])

    def test_plan_launch_handler(self):
        out = self.tools()["plan_launch"].handler({"destination": "leo_freeflyer", "kits": ["kit-4"],
                                                  "vehicle_assembly_id": "asm-300"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["actions"][-1]["kind"], "launch_transit")

    def test_history_and_window_handlers(self):
        tools = self.tools()
        self.assertEqual(tools["launch_history"].handler({})["launches"], 2)
        self.assertTrue(tools["launch_window"].handler({})["go"])

    def test_handlers_never_raise(self):
        tools = self.tools()
        bad_inputs = [None, "junk", {}, {"destination": 5}, {"destination": "leo_freeflyer", "kits": "kit-4"},
                      {"destination": "leo_freeflyer", "kits": [1, None]}, {"destination": "x", "kits": [],
                                                                            "spaceport": "earth_nowhere"}]
        for args in bad_inputs:
            out = tools["plan_launch"].handler(args)
            self.assertIsInstance(out, dict)
        self.assertIn("error", tools["plan_launch"].handler("junk"))
        self.assertIn("error", tools["plan_launch"].handler({}))
        self.assertIn("error", tools["plan_launch"].handler({"destination": "leo_freeflyer", "kits": "kit-4"}))

    def test_handlers_survive_broken_state(self):
        class Broken:
            def __getattr__(self, name):
                raise RuntimeError("db gone")
        planner = LaunchPlanner(Broken())
        for t in launch_tools(planner):
            out = t.handler({"destination": "leo_freeflyer", "kits": []} if t.name == "plan_launch" else {})
            self.assertIsInstance(out, dict)
            self.assertTrue("error" in out or out.get("ok") is False, out)


if __name__ == "__main__":
    unittest.main()
