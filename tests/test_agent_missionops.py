"""Mission physics & ops (groundseg.agent.missionops) and the launch planner's parking-orbit staging."""
from __future__ import annotations

import copy
import unittest

from groundseg.agent import missionops as mo
from groundseg.agent.launch import LaunchPlanner
from groundseg.agent.missionops import MissionOps, missionops_tools
from tests.test_agent_launch import CATALOG, SP, LaunchTestBase, make_snapshot

K3 = {"name": "GeoLifter-K3", "dry_mass_t": 69.60347157190635, "cargo_capacity_t": 10.0, "isp_s": 463.79,
      "high_thrust_isp_s": 463.79, "propellant_capacity_t": 770.0, "import_cost": 292005.0,
      "fairing": {"mass_t": 1.6153846153846154},
      "stages": [{"name": "S1", "dry_mass_t": 44.68634782608696, "propellant": "methalox", "propellant_mass_t": 550.0,
                  "reusable": True},
                 {"name": "S2", "dry_mass_t": 16.371304347826086, "propellant": "hydrolox", "propellant_mass_t": 190.0,
                  "reusable": False},
                 {"name": "Kick", "dry_mass_t": 3.110434782608696, "propellant": "hydrolox", "propellant_mass_t": 30.0,
                  "reusable": False}]}
SUNSAT_G1 = {"name": "SunSat-G1", "frame": "frame_orbital", "modules": ["solar_power_transmitter", "radiator"],
             "base_heat_gen_kw": 71.0, "heat_reject_kw": 222.0, "base_power_draw_kw": 17.5,
             "power_gen_solar_kw": 420.0, "battery_capacity_kwh": 110.0, "dry_mass_t": 7.8, "stages": []}
HOT = dict(SUNSAT_G1, name="Hot-1", modules=["solar_power_transmitter"], heat_reject_kw=42.0)


class PhysicsTest(unittest.TestCase):
    def test_transfer_dv_matches_server_receipt(self):
        # server: "Lambert departure ...: leo_return -> meo_ring (Δv 5092 m/s ...)" x4
        dv = mo.earth_transfer_dv_ms(6778, 51.64, 112, 26578, 55.0, 45)
        self.assertAlmostEqual(dv, 5092, delta=1.0)

    def test_prop_rule_matches_server_receipt(self):
        # SunTug-2 dry 10.003 t, Isp 473.2, 5092 m/s -> "cruise prop 19.97t"
        self.assertAlmostEqual(mo.prop_needed_t(10.003, 5092, 473.2), 19.97, delta=0.02)
        # Heavy-A plane change 1810 m/s with payload 23.4 t -> 23.03 t
        self.assertAlmostEqual(mo.prop_needed_t(23.4 + 19.927 + 4.46, 1810, 469.22), 23.03, delta=0.05)

    def test_k3_onward_budget_short_with_stand_residual(self):
        b = mo.onward_leg_budget(K3, 7.8, 5092, residual_fuel_t=33.9)
        self.assertAlmostEqual(b["dry_after_ascent_t"], 23.30, delta=0.01)
        self.assertFalse(b["feasible"])
        self.assertGreater(b["shortfall_t"], 25)

    def test_steady_temp_and_regime(self):
        t = mo.steady_bus_temp(71, 222, 198, 198, 7.8)
        self.assertTrue(260 < t < 300, t)
        self.assertEqual(mo.thermal_regime(t), "nominal")
        self.assertEqual(mo.thermal_regime(400), "runaway")
        self.assertGreater(mo.steady_bus_temp(71, 42, 198), 345)

    def test_low_parking(self):
        self.assertTrue(mo.is_low_parking(CATALOG, "leo_return"))
        self.assertFalse(mo.is_low_parking(CATALOG, "meo_ring"))
        self.assertFalse(mo.is_low_parking(CATALOG, "geo_ring"))


class StagingBase(LaunchTestBase):
    def setUp(self):
        super().setUp()
        snap = make_snapshot()
        snap["blueprints"]["bp-k3"] = K3
        snap["blueprints"]["bp-sunsat"] = SUNSAT_G1
        snap["blueprints"]["bp-hot"] = HOT
        snap["assemblies"]["asm-k3"] = {"assembly_id": "asm-k3", "label": "k3", "blueprint_id": "bp-k3",
                                        "node_id": SP, "in_transit": False, "flight_programs": {},
                                        "fuel_lox_t": 0.0, "fuel_lch4_t": 0.0, "fuel_lh2_t": 0.0, "health": 1.0}
        snap["flight_software"] = {"gnc-1": {"id": "gnc-1", "name": "asc-v1", "phase": "ascent", "created_tick": 10},
                                   "gnc-2": {"id": "gnc-2", "name": "asc-v2", "phase": "ascent", "created_tick": 20}}
        self.store.snapshot("state_snapshots", 400, "telemetry_compact", snap)


class LaunchStagingTest(StagingBase):
    def test_meo_launch_stages_through_parking_orbit(self):
        p = LaunchPlanner(self.state).plan("meo_ring", ["kit-4"], vehicle_assembly_id="asm-k3")
        lt = [a for a in p.actions if a["kind"] == "launch_transit"]
        self.assertEqual(len(lt), 1)
        self.assertNotEqual(lt[0]["destination_node"], "meo_ring")
        self.assertTrue(mo.is_low_parking(self.catalog, lt[0]["destination_node"]))
        self.assertEqual(p.launch_node, lt[0]["destination_node"])
        onward = p.followups[0]
        self.assertEqual(onward["kind"], "launch_transit")
        self.assertEqual(onward["destination_node"], "meo_ring")
        self.assertEqual(onward["kits"], ["kit-4"])
        self.assertGreater(onward["tof_hours"], 1.0)
        self.assertNotIn("launch_azimuth_deg", onward)
        self.assertEqual(p.followups[1]["kind"], "deploy_kit")
        self.assertTrue(any("WARNING" in n and "no propulsion" in n for n in p.notes), p.notes)

    def test_unbound_ascent_is_problem_with_prerequisite(self):
        p = LaunchPlanner(self.state).plan("leo_return", ["kit-4"], vehicle_assembly_id="asm-k3")
        self.assertFalse(p.ok)
        self.assertEqual(p.prerequisites, [{"kind": "bind_flight_software", "assembly_id": "asm-k3",
                                            "phase": "ascent", "program_id": "gnc-2"}])
        self.assertTrue(all(a["kind"] != "bind_flight_software" for a in p.actions))
        self.assertTrue(any("booster_landing" in n for n in p.notes), p.notes)
        self.assertEqual(p.followups[0]["kind"], "deploy_kit")  # LEO destination: no onward leg

    def test_residual_fuel_shortfall_is_problem(self):
        p = LaunchPlanner(self.state).plan("meo_ring", ["kit-4"], vehicle_assembly_id="asm-k3", residual_fuel_t=33.9)
        self.assertTrue(any("short" in s for s in p.problems), p.problems)


class MissionOpsToolsTest(StagingBase):
    def test_thermal_ok_and_hot(self):
        ops = MissionOps(self.state)
        ok = ops.thermal_power_check("SunSat-G1", node="meo_ring")
        self.assertEqual(ok["regime"], "nominal")
        self.assertGreaterEqual(ok["max_duty_nominal"], 1.0)
        self.assertIsNotNone(ok["repair_below_health"])
        self.assertGreater(ok["beamed_energy"]["usd_per_tick_est"], 0)
        hot = ops.thermal_power_check("bp-hot", node="meo_ring")
        self.assertNotEqual(hot["regime"], "nominal")
        self.assertTrue(hot["flags"])

    def test_tools_never_raise(self):
        tools = {t.name: t for t in missionops_tools(MissionOps(self.state))}
        self.assertEqual(set(tools), {"thermal_power_check", "preflight_checklist"})
        self.assertIn("error", tools["thermal_power_check"].handler({"blueprint": "nope"}))
        self.assertIn("error", tools["preflight_checklist"].handler({}))
        out = tools["preflight_checklist"].handler({"assembly_id": "asm-k3", "destination": "meo_ring",
                                                     "kits": ["kit-4"]})
        self.assertFalse(out["ready_to_launch"])
        self.assertEqual(out["ordered_steps"][0]["owner"], "engineering")
        kinds = [s["action"]["kind"] for s in out["ordered_steps"] if s["action"]]
        self.assertLess(kinds.index("refuel_assembly"), kinds.index("launch_transit"))


if __name__ == "__main__":
    unittest.main()
