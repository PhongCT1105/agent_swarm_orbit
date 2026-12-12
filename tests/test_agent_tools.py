"""Task 3: game-state facade, digest and read tools (offline: temp Store + fake client)."""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from groundseg.db import Store
from groundseg.agent.state import SNAPSHOT_EVERY_TICKS, GameState
from groundseg.agent.digest import MATCH_END_TICK, asset_metrics, build_digest
from groundseg.agent.tools import ToolSpec, build_read_tools, select_tools

FIXTURES = Path(__file__).parent / "fixtures"

READ_TOOL_NAMES = ["get_state", "get_market", "get_catalog", "get_events", "get_receipts", "get_asset_history",
                   "get_leaderboard", "get_rfps", "get_listings", "get_comms", "get_contracts", "read_docs",
                   "get_action_schema", "solve_azimuth", "plan_transfer", "validate_program", "economics"]


class FakeClient:
    """Counts metered compact pulls; never touches the network."""

    def __init__(self, store: Store, catalog: Optional[dict] = None):
        self.store = store
        self.compact_calls = 0
        self.catalog_calls = 0
        self.text_calls = []
        self._catalog = catalog if catalog is not None else {"tick": 1, "nodes": [], "earth_spaceports": []}

    def telemetry_compact(self) -> dict:
        self.compact_calls += 1
        pulse = self.store.latest_pulse() or {}
        return {"tick": pulse.get("tick"), "company_id": "co-36931", "name": "Starbound",
                "score": {"net_economic_value": 3_123_570.0, "physical_off_earth_assets_value": 24_256.0,
                          "company_id": "co-36931"}}

    def catalog(self) -> dict:
        self.catalog_calls += 1
        return self._catalog

    def market_macro(self) -> dict:
        return {"sectors": {}}

    def leaderboard(self) -> dict:
        return {"leaderboard": [], "tick": 0}

    def rfps(self) -> dict:
        return {"rfps": [], "tick": 0}

    def listings(self) -> dict:
        return {"listings": [], "tick": 0}

    def orderbook(self, node_id=None, commodity=None) -> dict:
        return {"orders": [], "tick": 0}

    def comms(self, since_tick=None) -> dict:
        return {"messages": [], "since_tick": since_tick}

    def contracts(self) -> dict:
        return {"contracts": []}

    def _request(self, method: str, path: str, **kw):
        assert (method, path) == ("GET", "/v1/schema")
        return json.loads((FIXTURES / "schema_v18.json").read_text())

    def get_text(self, path: str) -> str:
        self.text_calls.append(path)
        return f"# doc {path}\n\nbody text\n"


@dataclass
class FakeLesson:
    id: int
    text: str
    evidence: str
    created_tick: Optional[int]


class FakeMemory:
    def __init__(self, lessons=None, decisions=None, reports=None):
        self._lessons = lessons or []
        self._decisions = decisions or []
        self._reports = reports or []

    def lessons(self):
        return list(self._lessons)

    def recent_decisions(self, limit: int = 10):
        return list(self._decisions)[:limit]

    def cycle_reports(self, limit: int = 5):
        return list(self._reports)[:limit]


def _asset(aid: str, health: float, label: str = "ff", node: str = "leo_freeflyer", temp: float = 311.8) -> dict:
    return {"assembly_id": aid, "battery_kwh": 110.0, "bus_temp_k": temp, "fuel_t": 0.0, "has_fault": False,
            "health": health, "in_transit": False, "label": label, "link_tier": "high_gain_pass", "node_id": node,
            "power_ratio": 1.0}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        self.seq = 0
        self.client = FakeClient(self.store)
        self.state = GameState(self.store, self.client)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def pulse(self, tick: int, cash: float = 1_000_000.0, assemblies=None) -> None:
        self.seq += 1
        data = {"tick": tick, "cash": cash, "credit_debt": 0.0, "beamed_power_revenue_usd": 711_289.6,
                "orbital_compute_revenue_usd": 0.0, "assemblies": assemblies or [], "home_spaceport_id":
                "earth_vandenberg", "home_weather": {"clearance": "go"}}
        self.store.ingest(1, [{"seq": self.seq, "tick": tick, "kind": "telemetry_pulse", "data": data}])

    def packet(self, tick: int, kind: str, data: dict) -> None:
        self.seq += 1
        self.store.ingest(1, [{"seq": self.seq, "tick": tick, "kind": kind, "data": data}])


class SnapshotQuotaTest(_Base):
    def test_snapshot_respects_quota(self):
        self.assertEqual(SNAPSHOT_EVERY_TICKS, 9)
        self.pulse(100)
        for _ in range(5):
            self.assertIsNotNone(self.state.snapshot())
        self.assertEqual(self.client.compact_calls, 1)
        self.pulse(105)
        self.state.snapshot()
        self.assertEqual(self.client.compact_calls, 1)
        self.pulse(110)
        self.state.snapshot()
        self.assertEqual(self.client.compact_calls, 2)
        self.state.snapshot(force=True)
        self.assertEqual(self.client.compact_calls, 3)

    def test_pulse_tick_cash(self):
        self.assertIsNone(self.state.pulse())
        self.assertIsNone(self.state.tick())
        self.assertIsNone(self.state.cash())
        self.pulse(42, cash=123.5)
        self.assertEqual(self.state.tick(), 42)
        self.assertEqual(self.state.cash(), 123.5)

    def test_asset_latest_and_series(self):
        for t, h in ((1, 0.97), (2, 0.95), (3, 0.92)):
            self.pulse(t, assemblies=[_asset("asm-1", h), _asset("asm-2", 1.0)])
        latest = self.state.asset_latest()
        self.assertEqual(set(latest), {"asm-1", "asm-2"})
        self.assertAlmostEqual(latest["asm-1"]["health"], 0.92)
        series = self.state.asset_series("asm-1")
        self.assertEqual([s["health"] for s in series], [0.97, 0.95, 0.92])
        self.assertEqual([s["tick"] for s in series], [1, 2, 3])
        self.assertEqual(len(self.state.asset_series("asm-1", limit=2)), 2)

    def test_events_receipts_market_catalog_schema_doc(self):
        self.packet(10, "event", {"severity": "alert", "category": "thermal_runaway", "message": "hot", "tick": 10})
        self.packet(11, "event", {"severity": "info", "category": "impact", "message": "rock", "tick": 11})
        self.packet(12, "action_receipt", {"ok": False, "summary": "nope", "tick": 12})
        self.assertEqual(len(self.state.events(0)), 2)
        self.assertEqual([e["message"] for e in self.state.events(0, category="impact")], ["rock"])
        self.assertEqual(self.state.receipts(12)[0]["summary"], "nope")
        self.assertIsNone(self.state.market("macro"))
        self.store.snapshot("market_snapshots", 5, "macro", {"sectors": {"x": {}}})
        self.assertIn("sectors", self.state.market("macro"))
        self.state.catalog()
        self.state.catalog()
        self.assertEqual(self.client.catalog_calls, 1)
        self.assertIn("actions", self.state.schema())
        self.state.docs_dir = Path(self.tmp.name) / "docs"
        self.assertIn("body text", self.state.doc("physics"))
        self.state.doc("physics")
        self.assertEqual(self.client.text_calls, ["/docs/physics"])
        self.state.doc("skill")
        self.assertEqual(self.client.text_calls[-1], "/SKILL.md")
        with self.assertRaises(ValueError):
            self.state.doc("../etc/passwd")


class DigestTest(_Base):
    def test_asset_metrics_wear(self):
        series = [{"tick": 1 + i, **_asset("asm-1", h)} for i, h in enumerate((0.97, 0.95, 0.92, 0.90))]
        m = asset_metrics(series)
        self.assertAlmostEqual(m["wear_per_tick"], 0.0233, delta=0.002)
        self.assertAlmostEqual(m["ticks_to_5pct"], 36, delta=3)
        self.assertAlmostEqual(m["health"], 0.90)
        self.assertEqual(m["node_id"], "leo_freeflyer")
        self.assertEqual(m["samples"], 4)
        self.assertIn("bus_temp_k", m)

    def test_asset_metrics_not_wearing_and_after_repair(self):
        flat = [{"tick": t, **_asset("a", 1.0)} for t in range(5)]
        self.assertIsNone(asset_metrics(flat)["ticks_to_5pct"])
        repaired = [{"tick": t, **_asset("a", h)} for t, h in enumerate((0.80, 0.70, 1.0, 1.0, 1.0))]
        self.assertIsNone(asset_metrics(repaired)["ticks_to_5pct"])
        self.assertIsNone(asset_metrics([])["ticks_to_5pct"])

    def test_digest_contains_key_facts(self):
        for t, h in ((1000, 0.95), (1001, 0.94), (1002, 0.93)):
            self.pulse(t, cash=1_275_967.0, assemblies=[_asset("asm-37735", h, "ff-a"),
                                                         _asset("asm-37810", 1.0, "fixer", temp=286.8)])
        self.store.snapshot("market_snapshots", 1000, "macro", {"sectors": {"beamed_energy": {
            "clearing_price_usd": 392.7, "base_price_usd": 480.0, "saturation_ratio": 0.34, "unit_label": "MWh"}}})
        self.store.snapshot("market_snapshots", 1000, "rfps", {"rfps": [{"id": "rfp-1"}, {"id": "rfp-2"}], "tick": 1000})
        self.packet(1001, "event", {"severity": "alert", "category": "thermal_runaway", "message": "asm hot", "tick": 1001})
        memory = FakeMemory(
            lessons=[FakeLesson(1, "Orbital compute is oversupplied", "macro tick 1164", 1164)],
            decisions=[{"cycle_id": "c980", "tick": 980, "actions": [{"kind": "set_policy"}],
                        "verdict": {"approved": True}, "status": "dry_run"}],
            reports=[{"cycle_id": "c980", "tick": 980, "report": "did stuff"}])
        digest = build_digest(self.state, memory)
        self.assertIsInstance(digest, str)
        self.assertIn("1,275,967", digest)
        self.assertIn("asm-37735", digest)
        self.assertIn("asm-37810", digest)
        self.assertIn("Lessons: 1 active", digest)          # lessons now go per department, not in the shared digest
        from groundseg.agent.lessonindex import lessons_text
        self.assertIn("Orbital compute is oversupplied", lessons_text(memory, "treasury") + lessons_text(memory, "ceo"))
        self.assertIn(str(MATCH_END_TICK - 1002), digest)
        self.assertIn("beamed_energy", digest)
        self.assertIn("asm hot", digest)
        self.assertIn("set_policy", digest)
        self.assertIn("Open RFPs (accepting bids): 2", digest)
        self.assertLess(len(digest), 12_000)

    def test_digest_without_data_is_safe(self):
        digest = build_digest(self.state, FakeMemory())
        self.assertIsInstance(digest, str)
        self.assertLess(len(digest), 12_000)


class ToolsTest(_Base):
    def tools(self) -> dict:
        return {t.name: t for t in build_read_tools(self.state, FakeMemory())}

    def test_tool_names_and_order(self):
        tools = build_read_tools(self.state, FakeMemory())
        self.assertEqual([t.name for t in tools], READ_TOOL_NAMES)
        for t in tools:
            self.assertIsInstance(t, ToolSpec)
            self.assertEqual(t.input_schema["type"], "object")
            self.assertIs(t.input_schema.get("additionalProperties"), False)
            self.assertTrue(t.description)

    def test_select_tools(self):
        tools = build_read_tools(self.state, FakeMemory())
        picked = select_tools(tools, ["economics", "get_state", "read_docs"])
        self.assertEqual([t.name for t in picked], ["economics", "get_state", "read_docs"])
        self.assertEqual(select_tools(tools, []), [])
        with self.assertRaises(KeyError):
            select_tools(tools, ["get_state", "launch_nukes"])

    def test_economics_tool(self):
        out = self.tools()["economics"].handler({"capex_usd": 265_000, "revenue_per_tick": 725,
                                                 "wear_per_tick": 0.025, "remaining_ticks": 8_600})
        self.assertAlmostEqual(out["lifetime_ticks"], 38, delta=2)
        self.assertLess(out["net"], 0)
        for k in ("gross_revenue", "payback_ticks"):
            self.assertIn(k, out)

    def test_tool_output_truncated(self):
        huge = {"tick": 1, "modules": [{"id": f"mod_{i}", "name": f"Module {i}", "blob": "x" * 500}
                                       for i in range(2_000)]}
        self.client._catalog = huge
        tools = self.tools()
        for args in ({"section": "modules"}, {"section": "modules", "filter": "Module"}, {"section": "modules",
                                                                                          "id": "mod_7"}):
            out = tools["get_catalog"].handler(args)
            self.assertLessEqual(len(json.dumps(out)), 20_000, args)
        one = tools["get_catalog"].handler({"section": "modules", "id": "mod_7"})
        self.assertIn("mod_7", json.dumps(one))

    def test_read_handlers_return_json(self):
        catalog = json.loads((FIXTURES / "catalog_tick426.json").read_text())
        self.client._catalog = catalog
        self.pulse(426, assemblies=[_asset("asm-1", 0.9)])
        tools = self.tools()
        self.state.docs_dir = Path(self.tmp.name) / "docs"
        calls = {
            "get_state": {}, "get_market": {"source": "macro"}, "get_catalog": {"section": "nodes", "id": "leo_return"},
            "get_events": {"since_tick": 0}, "get_receipts": {"since_tick": 0},
            "get_asset_history": {"assembly_id": "asm-1"}, "get_leaderboard": {}, "get_rfps": {}, "get_listings": {},
            "get_comms": {}, "get_contracts": {}, "read_docs": {"name": "actions"},
            "get_action_schema": {"kind": "register_blueprint"},
            "solve_azimuth": {"spaceport_id": catalog["earth_spaceports"][0]["id"], "target_node": "leo_return"},
            "plan_transfer": {"from_node": "leo_return", "to_node": "geo_ring", "window_ticks": 2},
            "validate_program": {"source": "def step(telem, mem):\n    return {}\n"},
            "economics": {"capex_usd": 1, "revenue_per_tick": 1, "wear_per_tick": 0, "remaining_ticks": 10},
        }
        self.assertEqual(sorted(calls), sorted(READ_TOOL_NAMES))
        for name, args in calls.items():
            out = tools[name].handler(args)
            text = json.dumps(out)
            self.assertLessEqual(len(text), 20_000, name)
        self.assertEqual(tools["validate_program"].handler({"source": "def step(telem, mem):\n    return {}\n"})
                         ["problems"], [])
        self.assertIn("launch_azimuth_deg", json.dumps(tools["solve_azimuth"].handler(calls["solve_azimuth"])))

    def test_handler_errors_are_data(self):
        out = self.tools()["get_asset_history"].handler({})
        self.assertIn("error", out)


if __name__ == "__main__":
    unittest.main()
