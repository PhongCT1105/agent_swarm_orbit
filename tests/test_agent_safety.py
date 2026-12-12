"""Tests for the stateful safety layer (circuit breakers on top of the policy gate). Offline only."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from groundseg.agent.memory import AgentMemory
from groundseg.agent.safety import CAPEX_KINDS, SafetyConfig, SafetyLayer, SafetyStatus, safety_tools
from groundseg.agent.state import GameState
from groundseg.db import Store

US = "co-36931"


class NoNetworkClient:
    """Any attribute access means the safety layer tried to reach the server."""

    def __getattr__(self, name):
        raise AssertionError(f"safety layer must not call the client ({name})")


def asset(aid: str, fuel_t: float = 10.0, in_transit: bool = False, node: str = "earth_vandenberg") -> dict:
    return {"assembly_id": aid, "battery_kwh": 110.0, "bus_temp_k": 300.0, "fuel_t": fuel_t, "has_fault": False,
            "health": 0.9, "in_transit": in_transit, "label": aid, "link_tier": "high_gain_pass", "node_id": node,
            "power_ratio": 1.0}


def leaderboard(nev: float, others: float = 5_000_000.0) -> dict:
    return {"leaderboard": [
        {"rank": 1, "score": {"company_id": "co-other", "net_economic_value": others}},
        {"rank": 2, "score": {"company_id": US, "net_economic_value": nev}},
    ]}


SET_POLICY = {"kind": "set_policy", "assembly_id": "asm-1", "duty_cycle": 0.5}
SPOT_BUY = {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 5.0}
SPOT_SELL = {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": -5.0}
ORDER_SELL = {"kind": "post_market_order", "node_id": "earth", "commodity": "lox", "side": "sell",
              "limit_price": 100.0, "quantity": 2.0}
ORDER_BUY = dict(ORDER_SELL, side="buy")


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        self.store.set_meta("hello", {"company_id": US, "stream_epoch": 1})
        self.memory = AgentMemory(self.store)
        self.state = GameState(self.store, NoNetworkClient())
        self.seq = 0
        self.cfg = SafetyConfig()
        self.layer = SafetyLayer(self.store, self.memory, self.state, self.cfg)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    # -- synthetic stream ------------------------------------------------
    def pulse(self, tick: int, cash: float = 2_000_000.0, assemblies=None) -> None:
        self.seq += 1
        data = {"tick": tick, "cash": cash, "credit_debt": 0.0, "assemblies": assemblies or [],
                "home_weather": {"clearance": "clear"}}
        self.store.ingest(1, [{"seq": self.seq, "tick": tick, "kind": "telemetry_pulse", "data": data}])

    def receipt(self, tick: int, ok: bool, summary: str) -> None:
        self.seq += 1
        self.store.ingest(1, [{"seq": self.seq, "tick": tick, "kind": "action_receipt",
                               "data": {"ok": ok, "summary": summary}}])

    def lb(self, tick: int, nev: float) -> None:
        self.store.snapshot("market_snapshots", tick, "leaderboard", leaderboard(nev))

    def fresh_layer(self) -> SafetyLayer:
        return SafetyLayer(self.store, self.memory, self.state, self.cfg)


class CapexKindsTest(unittest.TestCase):
    def test_membership(self):
        for k in ("build_assembly", "launch_transit", "spot_trade", "post_market_order", "propose_p2p_contract",
                  "submit_rfp_bid", "build_earth_pad", "commission_shipyard_build", "buy_depot_fuel"):
            self.assertIn(k, CAPEX_KINDS)
        for k in ("design_parametric_vehicle", "register_blueprint", "set_policy", "repair_assembly"):
            self.assertNotIn(k, CAPEX_KINDS)


class HealthyTest(_Base):
    def test_no_data_not_frozen(self):
        st = self.layer.status(100)
        self.assertIsInstance(st, SafetyStatus)
        self.assertFalse(st.frozen)
        self.assertEqual(st.reasons, [])
        self.assertIsNone(st.until_tick)
        self.assertEqual(st.to_dict(), {"frozen": False, "reasons": [], "until_tick": None})

    def test_steady_state_allows_capex(self):
        for t in range(90, 101):
            self.pulse(t, cash=2_000_000.0)
            self.lb(t, 3_000_000.0)
        self.assertFalse(self.layer.status(100).frozen)
        self.assertEqual(self.layer.check([SPOT_BUY], 100), [])

    def test_status_defaults_to_state_tick(self):
        self.pulse(50)
        self.assertFalse(self.layer.status().frozen)

    def test_creates_table(self):
        n = self.store.conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='agent_safety_events'").fetchone()[0]
        self.assertEqual(n, 1)


class DrawdownBreakerTest(_Base):
    def test_nev_drawdown_trips_and_persists_then_expires(self):
        self.pulse(100)
        self.lb(100, 4_000_000.0)
        self.lb(150, 3_900_000.0)
        self.lb(200, 3_000_000.0)      # -25% vs window peak
        st = self.layer.status(200)
        self.assertTrue(st.frozen)
        self.assertEqual(st.until_tick, 200 + self.cfg.freeze_ticks)
        joined = " ".join(st.reasons)
        self.assertIn("drawdown", joined)
        self.assertIn("NEV", joined)
        self.assertIn("25.0%", joined)

        # persists across instances (read from the table)
        other = self.fresh_layer()
        st2 = other.status(230)
        self.assertTrue(st2.frozen)
        self.assertEqual(st2.until_tick, 260)
        self.assertIn("drawdown", " ".join(st2.reasons))

        # expires; evidence before the trip does not re-trip it
        st3 = other.status(261)
        self.assertFalse(st3.frozen)
        self.assertIsNone(st3.until_tick)

    def test_drop_outside_window_ignored(self):
        self.lb(100, 4_000_000.0)      # older than 200 ticks at tick 400
        self.lb(390, 3_000_000.0)
        self.lb(400, 3_000_000.0)
        self.assertFalse(self.layer.status(400).frozen)

    def test_small_drop_ok(self):
        self.lb(100, 4_000_000.0)
        self.lb(200, 3_500_000.0)      # -12.5%
        self.assertFalse(self.layer.status(200).frozen)

    def test_falls_back_to_cash_without_nev(self):
        self.store.set_meta("hello", {"company_id": "co-not-on-board"})
        for t, cash in ((100, 2_000_000.0), (150, 1_900_000.0), (200, 1_500_000.0)):
            self.pulse(t, cash=cash)
        st = self.layer.status(200)
        self.assertTrue(st.frozen)
        joined = " ".join(st.reasons)
        self.assertIn("drawdown", joined)
        self.assertIn("cash", joined)


class FailedReceiptBreakerTest(_Base):
    def test_three_failures_trip(self):
        for t in (90, 95, 99):
            self.receipt(t, False, "unknown assembly 'asm-9'")
        st = self.layer.status(100)
        self.assertTrue(st.frozen)
        self.assertIn("failed receipts", " ".join(st.reasons))
        self.assertIn("3", " ".join(st.reasons))

    def test_weather_scrub_and_ok_and_old_excluded(self):
        self.receipt(50, False, "old failure")       # outside 40-tick window at tick 100
        self.receipt(90, False, "WEATHER SCRUB at 'earth_vandenberg': wind")
        self.receipt(91, False, "WEATHER SCRUB at 'earth_vandenberg': wind")
        self.receipt(92, True, "launched")
        self.receipt(93, False, "real failure")
        self.receipt(94, False, "real failure 2")
        self.assertFalse(self.layer.status(100).frozen)

    def test_freeze_expires(self):
        for t in (90, 95, 99):
            self.receipt(t, False, "boom")
        self.assertTrue(self.layer.status(100).frozen)
        self.assertTrue(self.layer.status(159).frozen)
        self.assertFalse(self.layer.status(160).frozen)


class ExternalSpendBreakerTest(_Base):
    def test_unexplained_cash_drop_trips(self):
        self.pulse(90, cash=2_000_000.0)
        self.pulse(95, cash=1_990_000.0)
        self.pulse(100, cash=1_800_000.0)            # -200k, nothing recorded
        st = self.layer.status(100)
        self.assertTrue(st.frozen)
        joined = " ".join(st.reasons)
        self.assertIn("external spend", joined)
        self.assertIn("200,000", joined)

    def test_recorded_spend_explains_drop(self):
        self.memory.record_spend(95, 180_000.0, "agent:batch")
        self.pulse(90, cash=2_000_000.0)
        self.pulse(100, cash=1_800_000.0)            # 200k <= 180k + 50k
        self.assertFalse(self.layer.status(100).frozen)

    def test_small_drop_ok(self):
        self.pulse(90, cash=2_000_000.0)
        self.pulse(100, cash=1_960_000.0)
        self.assertFalse(self.layer.status(100).frozen)


class CheckTest(_Base):
    def freeze(self):
        for t in (90, 95, 99):
            self.receipt(t, False, "boom")
        self.assertTrue(self.layer.status(100).frozen)

    def test_capex_blocked_while_frozen_but_safe_actions_allowed(self):
        self.freeze()
        reasons = self.layer.check([SPOT_BUY], 101)
        self.assertTrue(reasons)
        self.assertTrue(any(r.startswith("capex frozen") for r in reasons))
        self.assertTrue(any(r.startswith("capex frozen") for r in self.layer.check([ORDER_BUY], 101)))
        self.assertEqual(self.layer.check([SET_POLICY], 101), [])
        self.assertEqual(self.layer.check([SPOT_SELL], 101), [])
        self.assertEqual(self.layer.check([ORDER_SELL], 101), [])
        self.assertEqual(self.layer.check([SET_POLICY, SPOT_SELL, ORDER_SELL], 101), [])

    def test_capex_allowed_after_expiry(self):
        self.freeze()
        self.assertEqual(self.layer.check([SPOT_BUY], 160), [])

    def test_unfreeze(self):
        self.freeze()
        self.layer.unfreeze("operator reviewed failures")
        self.assertFalse(self.layer.status(101).frozen)
        self.assertEqual(self.layer.check([SPOT_BUY], 101), [])
        self.assertFalse(self.fresh_layer().status(102).frozen)
        rows = self.store.conn.execute("SELECT kind FROM agent_safety_events ORDER BY id").fetchall()
        self.assertEqual([r["kind"] for r in rows], ["freeze", "unfreeze"])

    def test_new_failures_after_unfreeze_trip_again(self):
        self.freeze()
        self.layer.unfreeze("ok")
        for t in (110, 111, 112):
            self.receipt(t, False, "boom again")
        self.assertTrue(self.layer.status(113).frozen)

    def test_duplicate_batch(self):
        actions = [SET_POLICY, {"kind": "repair_assembly", "assembly_id": "asm-1"}]
        self.store.outbox_put("k1", 100, "intent", actions, "queued")
        # same content, different key order -> still a duplicate
        reordered = [{"duty_cycle": 0.5, "assembly_id": "asm-1", "kind": "set_policy"},
                     {"assembly_id": "asm-1", "kind": "repair_assembly"}]
        self.assertIn("duplicate batch", " ".join(self.layer.check(reordered, 110)))
        # outside the window
        self.assertEqual(self.layer.check(actions, 131), [])
        # different content
        self.assertEqual(self.layer.check([SET_POLICY], 110), [])

    def test_duplicate_dry_run_counts_rejected_does_not(self):
        self.store.outbox_put("k1", 100, "i", [SET_POLICY], "dry_run")
        self.assertIn("duplicate batch", " ".join(self.layer.check([SET_POLICY], 101)))
        self.store.conn.execute("UPDATE outbox SET status='rejected'")
        self.assertEqual(self.layer.check([SET_POLICY], 101), [])

    def test_rate_limit(self):
        self.assertEqual(self.layer.check([SET_POLICY], 100, cycle_batches=11), [])
        self.assertIn("batch rate limit", " ".join(self.layer.check([SET_POLICY], 100, cycle_batches=12)))

    def test_preflight_launch(self):
        self.pulse(100, assemblies=[asset("asm-full", 10.0), asset("asm-dry", 0.0),
                                    asset("asm-fly", 5.0, in_transit=True)])
        launch = {"kind": "launch_transit", "assembly_id": "asm-full", "destination_node": "leo"}
        self.assertEqual(self.layer.check([launch], 100), [])
        r = self.layer.check([dict(launch, assembly_id="asm-dry")], 100)
        self.assertTrue(any(x.startswith("preflight") and "fuel" in x for x in r), r)
        r = self.layer.check([dict(launch, assembly_id="asm-ghost")], 100)
        self.assertTrue(any(x.startswith("preflight") and "asm-ghost" in x for x in r), r)
        # refuelled earlier in the same batch -> allowed
        self.assertEqual(self.layer.check([{"kind": "refuel_assembly", "assembly_id": "asm-dry"},
                                           dict(launch, assembly_id="asm-dry")], 100), [])

    def test_preflight_in_transit(self):
        self.pulse(100, assemblies=[asset("asm-fly", 5.0, in_transit=True), asset("asm-home", 5.0)])
        for kind in ("repack_assembly", "scrap_assembly"):
            r = self.layer.check([{"kind": kind, "assembly_id": "asm-fly"}], 100)
            self.assertTrue(any("in transit" in x for x in r), (kind, r))
            self.assertEqual(self.layer.check([{"kind": kind, "assembly_id": "asm-home"}], 100), [])
        r = self.layer.check([{"kind": "deploy_kit", "kit_id": "asm-fly"}], 100)
        self.assertTrue(any("in transit" in x for x in r), r)
        self.assertEqual(self.layer.check([{"kind": "deploy_kit", "kit_id": "kit-unknown"}], 100), [])

    def test_check_handles_garbage(self):
        self.assertEqual(self.layer.check([], 100), [])
        self.assertIsInstance(self.layer.check(["nope", {"no_kind": 1}], 100), list)


class ReconcileTest(_Base):
    def test_counts(self):
        self.store.outbox_put("a", 95, "i", [SET_POLICY], "pending")
        self.store.outbox_update("a", "queued", 200, {})
        self.store.outbox_put("b", 96, "i", [SPOT_BUY], "queued")
        self.store.outbox_put("c", 50, "i", [SPOT_BUY], "queued")      # before since_tick
        self.store.outbox_put("d", 97, "i", [SPOT_BUY], "rejected")
        self.receipt(96, True, "ok 1")
        self.receipt(97, True, "ok 2")
        self.receipt(98, False, "fail 1")
        self.receipt(40, False, "old fail")
        rec = self.layer.reconcile(90)
        self.assertEqual(rec["queued"], 2)
        self.assertEqual(rec["receipts_ok"], 2)
        self.assertEqual(rec["receipts_failed"], 1)
        self.assertEqual(rec["failed_summaries"], ["fail 1"])
        json.dumps(rec)


class ToolTest(_Base):
    def tool(self):
        tools = safety_tools(self.layer)
        self.assertEqual([t.name for t in tools], ["get_safety_status"])
        t = tools[0]
        self.assertEqual(t.input_schema.get("properties"), {})
        self.assertFalse(t.input_schema.get("additionalProperties"))
        return t

    def test_tool_reports_status_and_reconcile(self):
        self.pulse(100)
        for t in (90, 95, 99):
            self.receipt(t, False, "boom")
        out = self.tool().handler({})
        json.dumps(out)
        self.assertTrue(out["status"]["frozen"])
        self.assertEqual(out["reconcile"]["receipts_failed"], 3)

    def test_tool_never_raises(self):
        t = self.tool()
        self.store.close()                # every query now fails
        out = t.handler({})
        self.assertIn("error", out)
        self.store = Store(Path(self.tmp.name) / "t2.sqlite3")  # for tearDown

    def test_tool_without_tick(self):
        out = self.tool().handler({})
        self.assertFalse(out["status"]["frozen"])


if __name__ == "__main__":
    unittest.main()
