"""Signal detector: synthetic rows in a temp Store, fake client that never touches the network."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from groundseg.db import Store
from groundseg.agent.memory import AgentMemory
from groundseg.agent.signals import Signal, SignalDetector, signal_tools
from groundseg.agent.state import GameState
from groundseg.agent.tools import ToolSpec

EPOCH = 1
US = "co-1"


class FakeClient:
    """Any attribute access is a bug: the detector must work from the store alone."""

    def __getattr__(self, name):
        raise AssertionError(f"signals must not call the client ({name})")


class SignalTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "gs.sqlite3")
        self.state = GameState(self.store, FakeClient())
        self.det = SignalDetector(self.state, self.store)
        self.seq = 0
        self.store.reset_cursor(EPOCH, 0)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------ helpers
    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def pulse(self, tick, cash=1_000_000.0, revenue=0.0, clearance="clear", received_at=None):
        data = {"tick": tick, "cash": cash, "beamed_power_revenue_usd": revenue, "orbital_compute_revenue_usd": 0.0,
                "credit_debt": 0.0, "home_spaceport_id": "earth_vandenberg",
                "home_weather": {"clearance": clearance, "wind_shear_ms": 5.0}}
        self.store.conn.execute(
            "INSERT INTO packets(stream_epoch, seq, tick, kind, data, received_at) VALUES(?,?,?,?,?,?)",
            (EPOCH, self._next_seq(), tick, "telemetry_pulse", json.dumps(data),
             time.time() if received_at is None else received_at))

    def asm(self, tick, aid, health=0.9, temp=290.0, node="leo_freeflyer"):
        data = {"assembly_id": aid, "health": health, "bus_temp_k": temp, "node_id": node, "label": aid,
                "in_transit": False, "power_ratio": 1.0, "battery_kwh": 100.0}
        self.store.conn.execute(
            "INSERT INTO assembly_telemetry(stream_epoch, seq, tick, assembly_id, node_id, link_tier, in_transit, data) "
            "VALUES(?,?,?,?,?,?,?,?)", (EPOCH, self._next_seq(), tick, aid, node, "high_gain_pass", 0, json.dumps(data)))

    def macro(self, tick, sectors: dict):
        full = {sid: {"sector_id": sid, "base_price_usd": 100.0, **vals} for sid, vals in sectors.items()}
        self.store.snapshot("market_snapshots", tick, "macro",
                            {"tick": tick, "sectors": full, "macro_economy": {"sectors": full}})

    def leaderboard(self, tick, rows: list[tuple]):
        """rows: (rank, company_id, nev, off_earth)"""
        lb = [{"rank": r, "score": {"company_id": c, "name": c, "net_economic_value": n,
                                    "physical_off_earth_assets_value": o}} for r, c, n, o in rows]
        self.store.snapshot("market_snapshots", tick, "leaderboard", {"tick": tick, "leaderboard": lb})

    def kinds(self, signals, kind):
        return [s for s in signals if s.kind == kind]


class TestEmptyAndPersistence(SignalTestBase):
    def test_empty_db_scan_returns_empty(self):
        self.assertEqual(self.det.scan(), [])
        self.assertEqual(self.det.scan(tick=500), [])
        self.assertEqual(self.det.recent(), [])

    def test_table_created(self):
        r = self.store.conn.execute("SELECT name FROM sqlite_master WHERE name='agent_signals'").fetchone()
        self.assertIsNotNone(r)

    def test_signal_dataclass_fields(self):
        s = Signal(kind="k", severity="info", subject="x", message="m", tick=1, data={})
        self.assertEqual((s.kind, s.severity, s.subject, s.message, s.tick, s.data), ("k", "info", "x", "m", 1, {}))


class TestMarketDetectors(SignalTestBase):
    def test_market_shift(self):
        self.macro(100, {"beamed_energy": {"clearing_price_usd": 100.0, "saturation_ratio": 0.5},
                         "orbital_compute": {"clearing_price_usd": 100.0, "saturation_ratio": 0.5}})
        self.macro(125, {"beamed_energy": {"clearing_price_usd": 120.0, "saturation_ratio": 0.5},
                         "orbital_compute": {"clearing_price_usd": 105.0, "saturation_ratio": 0.5}})
        sigs = self.det.scan(tick=125)
        shift = self.kinds(sigs, "market_shift")
        self.assertEqual([s.subject for s in shift], ["beamed_energy"])
        self.assertEqual(shift[0].severity, "warning")
        self.assertEqual(shift[0].tick, 125)
        self.assertEqual(self.kinds(sigs, "saturation_cross"), [])

    def test_market_shift_needs_old_enough_reference(self):
        self.macro(120, {"beamed_energy": {"clearing_price_usd": 100.0, "saturation_ratio": 0.5}})
        self.macro(125, {"beamed_energy": {"clearing_price_usd": 150.0, "saturation_ratio": 0.5}})
        self.assertEqual(self.kinds(self.det.scan(tick=125), "market_shift"), [])

    def test_saturation_cross(self):
        self.macro(100, {"orbital_compute": {"clearing_price_usd": 100.0, "saturation_ratio": 0.9}})
        self.macro(105, {"orbital_compute": {"clearing_price_usd": 100.0, "saturation_ratio": 1.1}})
        sat = self.kinds(self.det.scan(tick=105), "saturation_cross")
        self.assertEqual(len(sat), 1)
        self.assertEqual(sat[0].subject, "orbital_compute")
        self.assertEqual(sat[0].severity, "warning")

    def test_saturation_cross_downward(self):
        self.macro(100, {"orbital_compute": {"clearing_price_usd": 100.0, "saturation_ratio": 1.4}})
        self.macro(105, {"orbital_compute": {"clearing_price_usd": 100.0, "saturation_ratio": 0.8}})
        self.assertEqual(len(self.kinds(self.det.scan(tick=105), "saturation_cross")), 1)

    def test_rival_move(self):
        self.store.set_meta("hello", {"company_id": US, "kind": "hello"})
        self.leaderboard(100, [(1, "co-3", 10e6, 1e6), (2, US, 2e6, 0.0), (5, "co-2", 1e6, 0.0),
                               (6, "co-4", 1e6, 0.0)])
        self.leaderboard(125, [(1, "co-3", 10.5e6, 1.6e6), (2, US, 1.7e6, 0.0), (5, "co-2", 1.3e6, 0.0),
                               (6, "co-4", 1.05e6, 0.0)])
        rm = {s.subject: s for s in self.kinds(self.det.scan(tick=125), "rival_move")}
        self.assertEqual(set(rm), {"co-3", US, "co-2"})
        self.assertEqual(rm["co-2"].severity, "info")
        self.assertEqual(rm["co-3"].severity, "alert")   # top 3, off-Earth assets +$600k
        self.assertEqual(rm[US].severity, "alert")       # our NEV -15%

    def test_rfp_open_once(self):
        self.pulse(100)
        self.store.snapshot("market_snapshots", 100, "rfps", {"tick": 100, "rfps": [
            {"id": "r-open", "title": "Open one", "bid_deadline_tick": 150, "payout": 1000.0},
            {"id": "r-closed", "title": "Closed one", "bid_deadline_tick": 50, "payout": 1000.0}]})
        det = SignalDetector(self.state, self.store, cooldown_ticks=0)
        rfp = self.kinds(det.scan(tick=100), "rfp_open")
        self.assertEqual([s.subject for s in rfp], ["r-open"])
        self.assertEqual(rfp[0].severity, "info")
        self.assertEqual(self.kinds(det.scan(tick=130), "rfp_open"), [])  # seen before, even with no cooldown


class TestAssetDetectors(SignalTestBase):
    def test_asset_wear_alert_and_warning(self):
        for i, t in enumerate(range(100, 106)):
            self.asm(t, "asm-fast", health=1.0 - 0.1 * i)       # 0.5 at t105, 0.1/tick -> 4.5 ticks
            self.asm(t, "asm-slow", health=0.85 - 0.03 * i)     # 0.70 at t105, 0.03/tick -> ~21.7 ticks
            self.asm(t, "asm-ok", health=0.9)
        self.pulse(105)
        wear = {s.subject: s for s in self.kinds(self.det.scan(), "asset_wear")}
        self.assertEqual(set(wear), {"asm-fast", "asm-slow"})
        self.assertEqual(wear["asm-fast"].severity, "alert")
        self.assertEqual(wear["asm-slow"].severity, "warning")
        self.assertEqual(wear["asm-fast"].tick, 105)

    def test_asset_hot(self):
        for t, (a, b, c) in zip((100, 101, 102), ((335, 361, 335), (338, 362, 340), (341, 365, 338))):
            self.asm(t, "asm-warm", temp=a)
            self.asm(t, "asm-cook", temp=b)
            self.asm(t, "asm-flat", temp=c)     # hot but not rising
        self.pulse(102)
        hot = {s.subject: s for s in self.kinds(self.det.scan(), "asset_hot")}
        self.assertEqual(set(hot), {"asm-warm", "asm-cook"})
        self.assertEqual(hot["asm-warm"].severity, "warning")
        self.assertEqual(hot["asm-cook"].severity, "alert")

    def test_asset_silent(self):
        self.asm(50, "asm-lost", health=0.8)
        self.asm(260, "asm-wreck", health=0.01)   # 40 ticks old but already a wreck
        self.asm(10, "asm-ancient", health=0.9)    # 290 ticks old: outside the window
        self.asm(300, "asm-live", health=0.9)
        self.asm(280, "asm-recent", health=0.9)   # 20 ticks old: lost
        self.pulse(300)
        silent = {s.subject: s for s in self.kinds(self.det.scan(), "asset_silent")}
        self.assertEqual(set(silent), {"asm-recent"})
        self.asm(250, "asm-lost2", health=0.5)
        silent = {s.subject: s for s in self.kinds(self.det.scan(), "asset_silent")}
        self.assertEqual(set(silent), {"asm-lost2"})
        self.assertEqual(silent["asm-lost2"].severity, "warning")


class TestPulseDetectors(SignalTestBase):
    def test_revenue_stall(self):
        for t in range(88, 101):
            self.pulse(t, revenue=5000.0)
        self.asm(100, "asm-sat", health=0.8, node="leo_freeflyer")
        stall = self.kinds(self.det.scan(), "revenue_stall")
        self.assertEqual(len(stall), 1)
        self.assertEqual(stall[0].severity, "warning")

    def test_revenue_flowing_no_stall(self):
        for t in range(88, 101):
            self.pulse(t, revenue=5000.0 + 100 * t)
        self.asm(100, "asm-sat", health=0.8, node="leo_freeflyer")
        self.assertEqual(self.kinds(self.det.scan(), "revenue_stall"), [])

    def test_revenue_stall_needs_healthy_off_earth_asset(self):
        for t in range(88, 101):
            self.pulse(t, revenue=5000.0)
        self.asm(100, "asm-pad", health=0.9, node="earth_vandenberg")
        self.asm(100, "asm-sick", health=0.2, node="leo_freeflyer")
        self.assertEqual(self.kinds(self.det.scan(), "revenue_stall"), [])

    def test_external_spend_alert_without_spend_table(self):
        t0 = time.time() - 100
        for i, t in enumerate(range(90, 101)):
            self.pulse(t, cash=1_000_000.0 - 20_000.0 * i, received_at=t0 + 2.5 * i)   # -200k
        ext = self.kinds(self.det.scan(), "external_spend")
        self.assertEqual(len(ext), 1)
        self.assertEqual(ext[0].severity, "alert")
        self.assertIn("not made by the agent", ext[0].message)

    def test_external_spend_explained_by_agent_spend(self):
        mem = AgentMemory(self.store)
        t0 = time.time() - 100
        for i, t in enumerate(range(90, 101)):
            self.pulse(t, cash=1_000_000.0 - 20_000.0 * i, received_at=t0 + 2.5 * i)
        mem.record_spend(95, 180_000.0, "test", now=t0 + 5)
        self.assertEqual(self.kinds(self.det.scan(), "external_spend"), [])

    def test_external_spend_partially_explained(self):
        mem = AgentMemory(self.store)
        t0 = time.time() - 100
        for i, t in enumerate(range(90, 101)):
            self.pulse(t, cash=1_000_000.0 - 20_000.0 * i, received_at=t0 + 2.5 * i)
        mem.record_spend(95, 100_000.0, "test", now=t0 + 5)
        self.assertEqual(len(self.kinds(self.det.scan(), "external_spend")), 1)

    def test_weather_change(self):
        self.pulse(97, clearance="scrub")
        self.pulse(98, clearance="scrub")
        self.pulse(99, clearance="clear")
        self.pulse(100, clearance="clear")
        w = self.kinds(self.det.scan(), "weather")
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0].severity, "info")
        self.assertIn("clear", w[0].message)

    def test_weather_steady_no_signal(self):
        for t in range(95, 101):
            self.pulse(t, clearance="clear")
        self.assertEqual(self.kinds(self.det.scan(), "weather"), [])


class TestCooldownRecentTools(SignalTestBase):
    def _shift_setup(self):
        self.macro(100, {"beamed_energy": {"clearing_price_usd": 100.0, "saturation_ratio": 0.5}})
        self.macro(125, {"beamed_energy": {"clearing_price_usd": 150.0, "saturation_ratio": 0.5}})

    def test_cooldown_dedup(self):
        self._shift_setup()
        self.assertEqual(len(self.kinds(self.det.scan(tick=125), "market_shift")), 1)
        self.assertEqual(self.kinds(self.det.scan(tick=130), "market_shift"), [])
        self.assertEqual(self.kinds(self.det.scan(tick=144), "market_shift"), [])
        self.assertEqual(len(self.kinds(self.det.scan(tick=145), "market_shift")), 1)
        rows = self.store.conn.execute("SELECT COUNT(*) FROM agent_signals WHERE kind='market_shift'").fetchone()[0]
        self.assertEqual(rows, 2)

    def test_cooldown_is_per_subject(self):
        self._shift_setup()
        self.det.scan(tick=125)
        self.macro(126, {"beamed_energy": {"clearing_price_usd": 150.0, "saturation_ratio": 0.5},
                         "orbital_compute": {"clearing_price_usd": 100.0, "saturation_ratio": 0.5}})
        self.macro(150, {"beamed_energy": {"clearing_price_usd": 100.0, "saturation_ratio": 0.5},
                         "orbital_compute": {"clearing_price_usd": 200.0, "saturation_ratio": 0.5}})
        subj = [s.subject for s in self.kinds(self.det.scan(tick=130), "market_shift")]
        self.assertEqual(subj, ["orbital_compute"])

    def test_recent_newest_first_and_severity_filter(self):
        self._shift_setup()
        self.det.scan(tick=125)                          # warning
        self.store.set_meta("hello", {"company_id": US})
        self.leaderboard(100, [(1, US, 2e6, 0.0)])
        self.leaderboard(130, [(1, US, 1e6, 0.0)])
        self.det.scan(tick=130)                          # alert (our NEV -50%)
        allr = self.det.recent()
        self.assertGreaterEqual(len(allr), 2)
        self.assertEqual(allr[0]["kind"], "rival_move")
        self.assertEqual(allr[0]["severity"], "alert")
        self.assertIsInstance(allr[0]["data"], dict)
        self.assertEqual([r["kind"] for r in self.det.recent(min_severity="alert")], ["rival_move"])
        warn = self.det.recent(min_severity="warning")
        self.assertEqual({r["severity"] for r in warn}, {"warning", "alert"})
        self.assertEqual(len(self.det.recent(limit=1)), 1)

    def test_signal_tools(self):
        tools = signal_tools(self.det)
        self.assertEqual(len(tools), 1)
        t = tools[0]
        self.assertIsInstance(t, ToolSpec)
        self.assertEqual(t.name, "get_signals")
        props = t.input_schema["properties"]
        self.assertEqual(set(props), {"min_severity", "limit"})
        self.assertEqual(props["min_severity"]["enum"], ["info", "warning", "alert"])
        self.assertFalse(t.input_schema.get("required"))
        self._shift_setup()
        self.det.scan(tick=125)
        out = t.handler({"min_severity": "warning", "limit": 5})
        self.assertIsInstance(out, dict)
        self.assertNotIn("error", out)
        self.assertEqual(out["signals"][0]["kind"], "market_shift")
        json.dumps(out)
        self.assertIn("signals", t.handler({}))
        self.assertIn("signals", t.handler(None))

    def test_signal_tools_never_raise(self):
        t = signal_tools(self.det)[0]
        self.assertIn("error", t.handler({"limit": "lots"}))
        self.assertIn("error", t.handler({"min_severity": "catastrophic"}))
        self.assertIn("error", t.handler("not a dict"))


if __name__ == "__main__":
    unittest.main()
