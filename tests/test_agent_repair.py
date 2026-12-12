"""Repair planner (offline: a duck-typed fake state, no network)."""
from __future__ import annotations

import json
import unittest

from groundseg.agent.repair import (CAPABILITY_BLOCKER, PARTS_BLOCKER, RepairPlanner, repair_needs, repair_text,
                                    repair_tools)
from groundseg.agent.tools import ToolSpec

BPS = {
    "bp-sat": {"name": "SunSat-G1", "frame": "frame_orbital", "modules": ["solar_power_transmitter", "radiator"]},
    "bp-fab": {"name": "ZG-Fab-1", "frame": "frame_orbital", "modules": ["shipyard_core", "solar_array", "radiator"]},
    "bp-rover": {"name": "Rover", "frame": "frame_mobile", "modules": []},
}


def series(aid, node, h0, wear, n=20, t0=100):
    return [{"assembly_id": aid, "node_id": node, "tick": t0 + i, "health": round(h0 - wear * i, 6),
             "battery_kwh": 110.0, "in_transit": False} for i in range(n)]


class FakeState:
    def __init__(self, assemblies, series_by_id, inventories=None, kits=None, now=119):
        self.snap = {"tick": now, "assemblies": assemblies, "blueprints": BPS,
                     "inventories": inventories or {}, "payload_kits": kits or {}}
        self.series_by_id = series_by_id
        self.now = now

    def cached_snapshot(self):
        return self.snap

    def tick(self):
        return self.now

    def asset_series(self, aid, limit=200):
        return list(self.series_by_id.get(aid, []))

    def asset_latest(self):
        return {aid: s[-1] for aid, s in self.series_by_id.items() if s}


def asm(aid, bp, node, health):
    return {"assembly_id": aid, "blueprint_id": bp, "node_id": node, "health": health, "label": aid,
            "in_transit": False, "battery_kwh": 110.0}


class RepairPlannerTests(unittest.TestCase):
    def test_no_repair_asset_blocks_and_timing(self):
        s = series("asm-sat", "leo_return", 0.86, 0.0009)
        st = FakeState({"asm-sat": asm("asm-sat", "bp-sat", "leo_return", s[-1]["health"])}, {"asm-sat": s})
        (row,) = RepairPlanner(st).plan()
        self.assertAlmostEqual(row["wear_per_tick"], 0.0009, places=6)
        h = s[-1]["health"]
        self.assertAlmostEqual(row["ticks_to_50pct"], round((h - 0.5) / 0.0009, 1), places=1)
        self.assertAlmostEqual(row["ticks_to_5pct"], round((h - 0.05) / 0.0009, 1), places=1)
        self.assertEqual(row["recommended_repair_tick"], 119 + int(-(-(h - 0.6) // 0.0009)))
        self.assertEqual(row["action"], {"kind": "repair_assembly", "assembly_id": "asm-sat"})
        self.assertTrue(any(CAPABILITY_BLOCKER in b for b in row["blockers"]))
        self.assertTrue(any(PARTS_BLOCKER in b for b in row["blockers"]))
        self.assertFalse(row["ready"])

    def test_ready_with_fab_and_parts(self):
        sat = series("asm-sat", "leo_return", 0.61, 0.001)
        fab = series("asm-fab", "leo_return", 1.0, 0.0)
        st = FakeState({"asm-sat": asm("asm-sat", "bp-sat", "leo_return", sat[-1]["health"]),
                        "asm-fab": asm("asm-fab", "bp-fab", "leo_return", 1.0)},
                       {"asm-sat": sat, "asm-fab": fab},
                       inventories={"leo_return": {"structural_parts": 2.0, "avionics": 0.5}})
        rows = {r["assembly_id"]: r for r in RepairPlanner(st).plan("leo_return")}
        r = rows["asm-sat"]
        self.assertEqual(r["repair_capable_here"], ["asm-fab"])
        self.assertEqual(r["blockers"], [])
        self.assertTrue(r["ready"])
        self.assertEqual(r["recommended_repair_tick"], 119)   # already below 60%
        self.assertEqual(r["local_inventory"], {"structural_parts": 2.0, "avionics": 0.5})

    def test_parts_shortfall_and_node_filter(self):
        sat = series("asm-sat", "leo_return", 0.9, 0.001)
        rov = series("asm-rov", "moon_south", 1.0, 0.0)
        far = series("asm-far", "moon_south", 0.7, 0.002)
        st = FakeState({"asm-sat": asm("asm-sat", "bp-sat", "leo_return", 0.88),
                        "asm-rov": asm("asm-rov", "bp-rover", "moon_south", 1.0),
                        "asm-far": asm("asm-far", "bp-sat", "moon_south", far[-1]["health"])},
                       {"asm-sat": sat, "asm-rov": rov, "asm-far": far},
                       inventories={"moon_south": {"structural_parts": 0.1}})
        rows = RepairPlanner(st).plan("moon_south")
        self.assertEqual({r["assembly_id"] for r in rows}, {"asm-rov", "asm-far"})
        r = next(r for r in rows if r["assembly_id"] == "asm-far")
        self.assertEqual(r["repair_capable_here"], ["asm-rov"])
        self.assertFalse(any(CAPABILITY_BLOCKER in b for b in r["blockers"]))
        self.assertTrue(any(PARTS_BLOCKER in b for b in r["blockers"]))

    def test_wreck_and_pending_kit(self):
        w = series("asm-w", "leo_return", 0.06, 0.001)
        st = FakeState({"asm-w": asm("asm-w", "bp-sat", "leo_return", 0.04)}, {"asm-w": w},
                       kits={"kit-1": {"blueprint_id": "bp-fab", "label": "fab", "node_id": "leo_return"}})
        (r,) = RepairPlanner(st).plan()
        self.assertTrue(r["wrecked"])
        self.assertFalse(r["ready"])
        self.assertTrue(any("wreck" in b for b in r["blockers"]))
        self.assertEqual(r["pending_repair_kits_here"], ["kit-1"])
        self.assertTrue(any("kit-1" in b for b in r["blockers"]))

    def test_telemetry_only_asset_matched_to_kit_blueprint(self):
        sat = series("asm-sat", "leo_return", 0.8, 0.001)
        fab = series("asm-new", "leo_return", 1.0, 0.0)
        for d in fab:
            d["label"] = "zgfab-1"
        st = FakeState({"asm-sat": asm("asm-sat", "bp-sat", "leo_return", 0.78)}, {"asm-sat": sat, "asm-new": fab},
                       kits={"kit-9": {"blueprint_id": "bp-fab", "label": "zgfab-1", "node_id": "leo_return"}})
        r = next(r for r in RepairPlanner(st).plan() if r["assembly_id"] == "asm-sat")
        self.assertEqual(r["repair_capable_here"], ["asm-new"])

    def test_needs_scale(self):
        self.assertEqual(repair_needs(0.6)["structural_parts_t"], 0.78)
        self.assertEqual(repair_needs(0.6)["avionics_t"], 0.15)
        self.assertAlmostEqual(repair_needs(0.9)["health_gain"], 0.1)
        self.assertEqual(repair_needs(1.0)["power_kwh"], 0.0)

    def test_text_and_tool(self):
        sats = {f"asm-{i}": series(f"asm-{i}", "leo_return", 0.9, 0.001) for i in range(30)}
        st = FakeState({k: asm(k, "bp-sat", "leo_return", v[-1]["health"]) for k, v in sats.items()}, sats)
        text = repair_text(RepairPlanner(st))
        self.assertLess(len(text), 600)
        self.assertIn("asm-", text)
        self.assertLess(len(repair_text(st)), 600)
        self.assertEqual(repair_text([]), "Repairs: no wearing assets.")
        tools = repair_tools(st)
        self.assertEqual([t.name for t in tools], ["repair_plan"])
        self.assertIsInstance(tools[0], ToolSpec)
        self.assertFalse(tools[0].input_schema["additionalProperties"])
        out = tools[0].handler({"node": "leo_return"})
        json.dumps(out)
        self.assertNotIn("error", out)
        self.assertEqual(tools[0].handler({"node": "nowhere"})["assets"], [])
        self.assertIn("error", tools[0].handler("bad"))

    def test_never_raises_on_broken_state(self):
        class Broken:
            def cached_snapshot(self):
                raise RuntimeError("boom")

        out = repair_tools(Broken())[0].handler({})
        self.assertIn("error", out)
        self.assertTrue(repair_text(Broken()).startswith("Repairs: unavailable"))
        self.assertEqual(RepairPlanner(object()).plan(), [])


if __name__ == "__main__":
    unittest.main()
