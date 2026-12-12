"""Closed learning loop: grading executed decisions against receipts, calibration, lesson mining.

Offline only: temp Store, synthetic proposals/outbox/receipts/telemetry, fake client that never
touches the network."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from groundseg.agent.learning import LearningLoop, learning_tools
from groundseg.agent.memory import AgentMemory
from groundseg.agent.state import GameState
from groundseg.agent.tools import ToolSpec
from groundseg.db import Store

EPOCH = 1
CID = "co-t"


class FakeClient:
    """Any attribute access is a bug: the learning loop must work from the store alone."""

    def __getattr__(self, name):
        raise AssertionError(f"learning loop touched the client: {name}")


class LearningTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        self.mem = AgentMemory(self.store)
        self.state = GameState(self.store, FakeClient())
        self.store.set_meta("hello", {"company_id": CID})
        self.store.reset_cursor(EPOCH, 0)
        self.seq = 0
        self.cycle_n = 0
        self.loop = LearningLoop(self.store, self.mem, self.state, maturity_ticks=60)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------ helpers
    def _packet(self, tick: int, kind: str, data: dict) -> None:
        self.seq += 1
        self.store.ingest(EPOCH, [{"seq": self.seq, "tick": tick, "kind": kind, "data": data}])

    def pulse(self, tick: int, cash: float = 2_000_000.0, assemblies: list | None = None) -> None:
        self._packet(tick, "telemetry_pulse", {"tick": tick, "cash": cash, "assemblies": assemblies or []})

    def receipt(self, tick: int, ok: bool, summary: str, created_id: str | None = None) -> None:
        self._packet(tick, "action_receipt", {"ok": ok, "summary": summary, "created_id": created_id, "tick": tick})

    def event(self, tick: int, severity: str, category: str, message: str) -> None:
        self._packet(tick, "event", {"severity": severity, "category": category, "message": message})

    def asm(self, tick: int, aid: str, health: float, node: str = "leo_freeflyer", label: str = "x",
            temp: float = 300.0) -> None:
        self.pulse(tick, assemblies=[{"assembly_id": aid, "health": health, "node_id": node, "label": label,
                                      "bus_temp_k": temp}])

    def nev(self, tick: int, value: float) -> None:
        self.store.snapshot("market_snapshots", tick, "leaderboard", {"leaderboard": [
            {"rank": 1, "score": {"company_id": "co-rival", "net_economic_value": 9e9}},
            {"rank": 2, "score": {"company_id": CID, "net_economic_value": value}}]})

    def dispatch(self, dept: str, actions: list, tick: int, est_cost: float = 0.0,
                 expected_value: float | None = None, http: str = "queued", proposal: bool = True) -> int:
        """Record what swarm.execute() records for one approved proposal (or a routine batch).
        Returns the proposal id (or the decision id for a routine batch)."""
        self.cycle_n += 1
        cycle = f"c{tick}-{1000 + self.cycle_n}"
        scope = f"{cycle}-{dept}"
        key = f"{CID}-{scope}-b0"
        pid = None
        rationale = "routine work"
        if proposal:
            pid = self.mem.record_proposal(cycle, dept, f"{dept} plan", actions, est_cost, expected_value, 0.6,
                                           "because", "evidence")
            rationale = f"[CEO approved #{pid}] because"
        self.store.outbox_put(key, tick, rationale[:200], actions, "pending")
        if http == "queued":
            self.store.outbox_update(key, "queued", 200, {"ok": True, "queued": len(actions)})
        elif http == "rejected":
            self.store.outbox_update(key, "rejected", 422, {"error": "unknown blueprint bp-x"})
        elif http == "dry_run":
            self.store.conn.execute("UPDATE outbox SET status='dry_run' WHERE idempotency_key=?", (key,))
        status = {"queued": "queued", "rejected": "rejected", "dry_run": "dry_run"}[http]
        did = self.mem.record_decision(scope, tick, actions, {"approved": True, "est_cost": est_cost,
                                                              "reasons": [], "flags": []},
                                       rationale, None, None, key, status)
        if pid is not None:
            self.mem.set_proposal_status(pid, "executed" if status in ("queued", "dry_run") else status,
                                         f"dispatch={status}")
            return pid
        return did

    def gate_reject(self, dept: str, tick: int, status: str = "rejected_by_gate") -> None:
        self.cycle_n += 1
        self.mem.record_decision(f"c{tick}-{1000 + self.cycle_n}-{dept}", tick, [{"kind": "build_assembly"}],
                                 {"approved": False, "reasons": ["reserve floor"]}, "x", None, None, None, status)

    def kit_action(self, label: str = "K1") -> dict:
        return {"kind": "build_assembly", "blueprint_id": "bp-1", "node_id": "earth_wallops", "packed": True,
                "label": label}


# ====================================================================== grading
class TestGrading(LearningTestBase):
    def test_successful_proposal_grades_A_with_cost_and_assets(self):
        pid = self.dispatch("launch", [self.kit_action("K1")], tick=100, est_cost=111_000.0)
        self.receipt(101, True, "packed payload kit 'K1' (kit-9, blueprint SunSat-G1, 7.8t) at earth_wallops "
                                "for $99900", "kit-9")
        self.receipt(130, True, "deployed kit kit-9 as 'K1-sat' (asm-50) at leo_freeflyer", "asm-50")
        self.asm(150, "asm-50", 0.9, label="K1-sat")
        self.pulse(161)
        grades = self.loop.grade()
        self.assertEqual(len(grades), 1)
        g = grades[0]
        for k in ("proposal_id", "department", "kinds", "est_cost", "actual_cost", "expected_value",
                  "realized_value", "success", "failure_reasons", "assets", "grade", "note"):
            self.assertIn(k, g)
        self.assertEqual(g["proposal_id"], pid)
        self.assertEqual(g["department"], "launch")
        self.assertEqual(g["kinds"], ["build_assembly"])
        self.assertTrue(g["success"])
        self.assertEqual(g["failure_reasons"], [])
        self.assertAlmostEqual(g["actual_cost"], 99_900.0)
        self.assertEqual(g["est_cost"], 111_000.0)
        self.assertEqual(g["grade"], "A")
        ids = {a["id"]: a for a in g["assets"]}
        self.assertIn("kit-9", ids)
        self.assertIn("asm-50", ids)
        self.assertAlmostEqual(ids["asm-50"]["health"], 0.9)
        self.assertEqual(ids["asm-50"]["status"], "alive")
        self.assertIsInstance(g["note"], str)
        json.dumps(g)  # JSON-serialisable

    def test_failed_receipt_grades_F_with_reason(self):
        pid = self.dispatch("launch", [{"kind": "refuel_assembly", "assembly_id": "asm-7", "lox_tonnes": 17.11}],
                            tick=200, est_cost=5_000.0)
        self.receipt(201, False, "insufficient lox at 'leo_return': need 17.11t, have 7.80t")
        self.pulse(260)
        g = self.loop.grade()[0]
        self.assertEqual(g["proposal_id"], pid)
        self.assertFalse(g["success"])
        self.assertEqual(g["grade"], "F")
        self.assertTrue(any("insufficient lox" in r for r in g["failure_reasons"]), g["failure_reasons"])

    def test_http_rejected_dispatch_grades_F(self):
        self.dispatch("engineering", [{"kind": "register_blueprint", "name": "X"}], tick=10, http="rejected")
        self.pulse(80)
        g = self.loop.grade()[0]
        self.assertEqual(g["grade"], "F")
        self.assertFalse(g["success"])
        self.assertTrue(any("rejected" in r for r in g["failure_reasons"]))

    def test_unconfirmed_action_is_not_success_but_not_F(self):
        self.dispatch("ops", [{"kind": "set_policy", "assembly_id": "asm-1", "duty_cycle": 0.5}], tick=10)
        self.pulse(80)
        g = self.loop.grade()[0]
        self.assertFalse(g["success"])
        self.assertEqual(g["grade"], "C")
        self.assertTrue(any("no receipt" in r for r in g["failure_reasons"]))

    def test_cost_overrun_detected(self):
        self.dispatch("launch", [{"kind": "build_assembly", "blueprint_id": "bp-2", "node_id": "earth_x",
                                  "packed": False, "label": "H1"}], tick=300, est_cost=50_000.0)
        self.receipt(301, True, "built 'H1' (asm-7) at earth_x for $80000", "asm-7")
        self.pulse(361)
        g = self.loop.grade()[0]
        self.assertTrue(g["success"])
        self.assertAlmostEqual(g["actual_cost"], 80_000.0)
        self.assertTrue(g.get("cost_overrun"))
        self.assertEqual(g["grade"], "B")
        self.assertIn("overrun", g["note"])

    def test_design_cost_is_not_cash_spent(self):
        self.dispatch("engineering", [{"kind": "design_parametric_vehicle", "name": "Lifter-H"}], tick=10)
        self.receipt(11, True, "designed parametric vehicle 'Lifter-H' (bp-3, Earth/Orbital, dry=75.5t, "
                               "prop=820.0t, cost=$329811)", "bp-3")
        self.pulse(80)
        g = self.loop.grade()[0]
        self.assertEqual(g["actual_cost"], 0.0)
        self.assertEqual(g["grade"], "A")

    def test_maturity_respected(self):
        self.dispatch("launch", [self.kit_action()], tick=100, est_cost=1.0)
        self.receipt(101, True, "packed payload kit 'K1' (kit-9, blueprint B, 7.8t) at earth_wallops for $1")
        self.pulse(130)
        self.assertEqual(self.loop.grade(), [])
        self.assertEqual(self.loop.grade(tick=159), [])
        self.assertEqual(len(self.loop.grade(tick=160)), 1)

    def test_idempotent(self):
        self.dispatch("launch", [self.kit_action()], tick=100)
        self.receipt(101, True, "packed payload kit 'K1' (kit-9, blueprint B, 7.8t) at earth_wallops for $1")
        self.pulse(200)
        self.assertEqual(len(self.loop.grade()), 1)
        self.assertEqual(self.loop.grade(), [])
        again = LearningLoop(self.store, self.mem, self.state)
        self.assertEqual(again.grade(), [])
        n = self.store.conn.execute("SELECT COUNT(*) AS n FROM agent_outcomes").fetchone()["n"]
        self.assertEqual(n, 1)

    def test_receipts_are_not_double_claimed(self):
        a = self.dispatch("engineering", [{"kind": "register_blueprint", "name": "SunSat-G1"},
                                          {"kind": "register_blueprint", "name": "SunSat-G2"}], tick=100)
        b = self.dispatch("engineering", [{"kind": "register_blueprint", "name": "SunSat-G3"}], tick=100)
        self.receipt(101, True, "registered blueprint 'SunSat-G2' (bp-12)", "bp-12")
        self.receipt(101, True, "registered blueprint 'SunSat-G1' (bp-11)", "bp-11")
        self.receipt(101, False, "blueprint 'SunSat-G3' requires Vacuum Orbital Shipyard assembly")
        self.pulse(200)
        by = {g["proposal_id"]: g for g in self.loop.grade()}
        self.assertEqual(by[a]["grade"], "A")
        self.assertTrue(by[a]["success"])
        self.assertEqual(by[b]["grade"], "F")

    def test_routine_decision_is_graded(self):
        did = self.dispatch("treasury", [{"kind": "spot_trade", "commodity": "lox", "delta_tonnes": 100,
                                          "node_id": "earth_x"}], tick=50, proposal=False)
        self.receipt(51, True, "bought 100.00t lox at earth_x for $15500 ($155/t)")
        self.pulse(120)
        g = self.loop.grade()[0]
        self.assertIsNone(g["proposal_id"])
        self.assertEqual(g["decision_ids"], [did])
        self.assertEqual(g["department"], "treasury")
        self.assertAlmostEqual(g["actual_cost"], 15_500.0)
        self.assertTrue(g["success"])

    def test_dry_run_not_graded(self):
        self.dispatch("bizdev", [{"kind": "set_earth_pad_tariff", "spaceport_id": "earth_x"}], tick=10,
                      http="dry_run")
        self.pulse(200)
        self.assertEqual(self.loop.grade(), [])

    def test_realized_value_from_nev_delta(self):
        self.dispatch("launch", [self.kit_action()], tick=100, expected_value=100_000.0)
        self.receipt(101, True, "packed payload kit 'K1' (kit-9, blueprint B, 7.8t) at earth_wallops for $1")
        self.nev(95, 4_000_000.0)
        self.nev(158, 4_030_000.0)
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertAlmostEqual(g["realized_value"], 30_000.0)
        self.assertEqual(g["grade"], "B")   # 30% of the promised value realized

    def test_realized_value_net_of_prior_trend(self):
        self.dispatch("launch", [self.kit_action()], tick=100, expected_value=100_000.0)
        self.receipt(101, True, "packed payload kit 'K1' (kit-9, blueprint B, 7.8t) at earth_wallops for $1")
        self.nev(35, 3_970_000.0)
        self.nev(95, 4_000_000.0)
        self.nev(155, 4_030_000.0)
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertAlmostEqual(g["nev_delta"], 30_000.0)
        self.assertAlmostEqual(g["realized_value"], 0.0)   # NEV only continued its prior trend

    def test_receipt_after_stream_reepoch_with_rewound_tick(self):
        """Live case: epoch 8 -> 9 rewound the server tick 2702 -> 2651; the receipt for a batch
        dispatched at tick 2702 arrived stamped tick 2667 in the new epoch."""
        self.store.record_epoch(EPOCH, {"kind": "hello"})
        pid = self.dispatch("launch", [{"kind": "build_assembly", "blueprint_id": "bp-38821", "node_id": "earth_w",
                                        "packed": False, "label": "lv-k3-pilot1"}], tick=2702, est_cost=292_005.0)
        self.store.record_epoch(2, {"kind": "hello"})
        self.seq = 0
        self.store.ingest(2, [{"seq": 1, "tick": 2667, "kind": "action_receipt",
                               "data": {"ok": True, "summary": "built 'lv-k3-pilot1' (asm-38830) at earth_w for $262805",
                                        "created_id": "asm-38830"}},
                              {"seq": 2, "tick": 2770, "kind": "telemetry_pulse",
                               "data": {"tick": 2770, "cash": 1.0, "assemblies": []}}])
        g = self.loop.grade(tick=2770)[0]
        self.assertEqual(g["proposal_id"], pid)
        self.assertTrue(g["success"], g["failure_reasons"])
        self.assertAlmostEqual(g["actual_cost"], 262_805.0)

    def test_receipt_ingested_before_dispatch_is_not_matched(self):
        self.store.record_epoch(EPOCH, {"kind": "hello"})
        self.receipt(100, True, "registered blueprint 'Old' (bp-1)")
        self.store.conn.execute("UPDATE packets SET received_at = received_at - 100")
        self.dispatch("engineering", [{"kind": "register_blueprint", "name": "Old"}], tick=100)
        self.pulse(200)
        g = self.loop.grade()[0]
        self.assertFalse(g["success"])
        self.assertEqual(g["grade"], "C")

    def test_dead_asset_demerit(self):
        self.dispatch("launch", [{"kind": "build_assembly", "blueprint_id": "bp-2", "node_id": "earth_x",
                                  "packed": False, "label": "S1"}], tick=10)
        self.receipt(11, True, "built 'S1' (asm-8) at earth_x for $100", "asm-8")
        self.asm(40, "asm-8", 0.02)
        self.pulse(80)
        g = self.loop.grade()[0]
        self.assertEqual({a["id"]: a["status"] for a in g["assets"]}["asm-8"], "wreck")
        self.assertEqual(g["grade"], "C")   # its only created assembly is a wreck


# ================================================================== calibration
class TestCalibration(LearningTestBase):
    def test_calibration_math(self):
        # launch: two successes (cost ratios 0.9 and 1.6), one failure; one gate rejection of 4 decisions
        self.dispatch("launch", [self.kit_action("A")], tick=10, est_cost=100_000.0)
        self.receipt(11, True, "packed payload kit 'A' (kit-1, blueprint B, 7.8t) at earth_x for $90000")
        self.dispatch("launch", [{"kind": "build_assembly", "blueprint_id": "bp-2", "node_id": "earth_x",
                                  "packed": False, "label": "H"}], tick=20, est_cost=50_000.0)
        self.receipt(21, True, "built 'H' (asm-2) at earth_x for $80000")
        self.dispatch("launch", [{"kind": "refuel_assembly", "assembly_id": "asm-2"}], tick=30, est_cost=10_000.0)
        self.receipt(31, False, "insufficient lox at 'earth_x': need 7.70t, have 6.59t")
        self.gate_reject("launch", 40)
        self.pulse(200)
        self.loop.grade()
        cal = self.loop.calibration()
        c = cal["launch"]
        self.assertEqual(c["n"], 3)
        self.assertAlmostEqual(c["success_rate"], 2 / 3)
        self.assertAlmostEqual(c["cost_accuracy"], (0.9 + 1.6) / 2)   # median of [0.9, 1.6]
        self.assertIsNone(c["value_realization"])
        self.assertAlmostEqual(c["rejection_rate"], 1 / 4)
        # grades: A (0.9x), B (1.6x overrun), F -> GPA (4 + 3 + 0) / 3
        self.assertAlmostEqual(c["avg_grade"], 7 / 3)
        # documented formula
        sr = (2 + 1) / (3 + 2)
        cost_score = 1 - min(1.0, abs(math.log2(1.25)))
        expected = sr * (0.5 + 0.5 * cost_score) * 1.0 * (0.5 + 0.5 * (1 - 0.25))
        self.assertAlmostEqual(c["trust"], expected, places=6)
        self.assertTrue(0.0 <= c["trust"] <= 1.0)
        # departments with no history are neutral
        self.assertEqual(cal["exploration"]["n"], 0)
        self.assertAlmostEqual(cal["exploration"]["trust"], 0.5)

    def test_safety_rejections_count(self):
        self.gate_reject("ops", 10, "rejected_by_safety")
        self.gate_reject("ops", 11, "rejected_by_gate")
        c = self.loop.calibration()["ops"]
        self.assertEqual(c["rejection_rate"], 1.0)
        self.assertLess(c["trust"], 0.5)


# ======================================================================= lessons
class TestLessonMining(LearningTestBase):
    def test_repeated_identical_failure_lesson_and_dedupe(self):
        self.receipt(1971, False, "off-Earth robotic repair at 'leo_freeflyer' requires 0.78t structural_parts "
                                  "(have 26.55t) + 0.15t avionics (have 0.01t)")
        self.receipt(1979, False, "off-Earth robotic repair at 'leo_freeflyer' requires 0.84t structural_parts "
                                  "(have 26.55t) + 0.17t avionics (have 0.01t)")
        self.receipt(1980, False, "unknown assembly 'asm-38060'")  # only once: no lesson
        self.pulse(1990)
        added = self.loop.mine_lessons()
        self.assertEqual(len(added), 1, added)
        les = added[0]
        self.assertIn("repair_assembly", les["text"])
        self.assertIn("2x", les["text"])
        self.assertIn("1971", les["evidence"])
        self.assertEqual(len(self.mem.lessons()), 1)
        self.assertEqual(self.loop.mine_lessons(), [])
        self.assertEqual(len(self.mem.lessons()), 1)

    def test_dedupe_against_similar_existing_lesson(self):
        self.receipt(10, False, "insufficient lox at 'leo_return': need 17.11t, have 7.80t")
        self.receipt(20, False, "insufficient lox at 'leo_return': need 17.11t, have 6.83t")
        self.pulse(30)
        cands = self.loop._candidates(30)
        self.assertTrue(cands)
        self.mem.add_lesson(cands[0]["text"].replace("2x", "3x"), "manual")
        self.assertEqual(self.loop.mine_lessons(), [])

    def test_asset_death_lesson(self):
        for t, h in ((1101, 1.0), (1120, 0.5), (1137, 0.0)):
            self.asm(t, "asm-37553", h, node="sso_polar", label="sun-a", temp=412.5)
        self.event(1137, "alert", "thermal_runaway", "CATASTROPHIC THERMAL RUNAWAY: sun-a (asm-37553) at sso_polar "
                                                     "reached 412.5K (> 395K) — avionics fried!")
        added = self.loop.mine_lessons()
        self.assertEqual(len(added), 1, added)
        text = added[0]["text"]
        self.assertIn("sso_polar", text)
        self.assertIn("sun-a", text)
        self.assertIn("36 ticks", text)
        self.assertIn("thermal runaway", text)
        self.assertEqual(self.loop.mine_lessons(), [])

    def test_cost_overrun_and_scrub_lessons(self):
        self.dispatch("launch", [{"kind": "build_assembly", "blueprint_id": "bp-2", "node_id": "earth_x",
                                  "packed": False, "label": "H1"}], tick=300, est_cost=50_000.0)
        self.receipt(301, True, "built 'H1' (asm-7) at earth_x for $80000")
        self.receipt(310, False, "WEATHER SCRUB at 'earth_vandenberg' (Vandenberg Space Force Base): "
                                 "wind_shear=36.4 m/s, lightning_risk=20%, next_clear_eta=3 ticks")
        self.pulse(400)
        added = self.loop.mine_lessons(max_new=5)
        rules = {a["rule"] for a in added}
        self.assertIn("cost_overrun", rules)
        self.assertIn("launch_scrub", rules)
        over = next(a for a in added if a["rule"] == "cost_overrun")
        self.assertIn("1.60x", over["text"])

    def test_max_new_bound(self):
        for i, node in enumerate(("a", "b", "c", "d")):
            self.receipt(10 + i, False, f"thing failed at '{node}x' because reason-{node}{node}{node}")
            self.receipt(20 + i, False, f"thing failed at '{node}x' because reason-{node}{node}{node}")
        self.pulse(40)
        self.assertLessEqual(len(self.loop.mine_lessons(max_new=2)), 2)

    def test_low_trust_lesson(self):
        for t in (10, 20, 30):
            self.dispatch("launch", [{"kind": "refuel_assembly", "assembly_id": f"asm-{t}"}], tick=t)
            self.receipt(t + 1, False, f"source tanker has insufficient propellant for asm-{t} batch {t}")
        self.pulse(200)
        self.loop.grade()
        self.assertLess(self.loop.calibration()["launch"]["trust"], 0.4)
        added = self.loop.mine_lessons(max_new=5)
        self.assertIn("low_trust", {a["rule"] for a in added})

    def test_repeated_failure_lesson_retired_after_fix(self):
        self.receipt(10, False, "insufficient lox at 'leo_return': need 17.11t, have 7.80t")
        self.receipt(20, False, "insufficient lox at 'leo_return': need 17.11t, have 6.83t")
        self.pulse(30)
        added = self.loop.mine_lessons(tick=30)
        self.assertEqual(len(added), 1)
        for t in (40, 50, 60):
            self.receipt(t, True, f"refueled asm-1 at leo_return: onboard now {t}.00t total")
        self.pulse(70)
        self.loop.mine_lessons(tick=70)
        self.assertEqual(self.mem.lessons(), [])
        self.assertEqual([r["lesson_id"] for r in self.loop.last_retired], [added[0]["lesson_id"]])


# ===================================================================== reporting
class TestReporting(LearningTestBase):
    def test_track_record_text_bounded(self):
        for i in range(40):
            self.dispatch("launch", [self.kit_action(f"K{i}" + "x" * 80)], tick=10 + i, est_cost=1000.0)
            self.receipt(11 + i, i % 3 != 0, f"packed payload kit 'K{i}" + "x" * 80 + f"' (kit-{i}, blueprint "
                         f"B, 7.8t) at earth_wallops for $1500")
        self.pulse(500)
        self.loop.grade()
        text = self.loop.track_record_text(limit=30)
        self.assertLess(len(text), 1500)
        self.assertIn("launch", text)
        self.assertIn("trust", text)

    def test_track_record_text_empty(self):
        text = self.loop.track_record_text()
        self.assertIsInstance(text, str)
        self.assertLess(len(text), 1500)


class TestTools(LearningTestBase):
    def tools(self):
        ts = learning_tools(self.loop)
        self.assertTrue(all(isinstance(t, ToolSpec) for t in ts))
        return {t.name: t for t in ts}

    def test_tool_names_and_schema(self):
        ts = self.tools()
        self.assertEqual(set(ts), {"get_track_record", "get_outcome"})
        for t in ts.values():
            self.assertEqual(t.input_schema["type"], "object")
            self.assertFalse(t.input_schema["additionalProperties"])

    def test_tools_return_data(self):
        pid = self.dispatch("launch", [self.kit_action()], tick=100)
        self.receipt(101, True, "packed payload kit 'K1' (kit-9, blueprint B, 7.8t) at earth_wallops for $1")
        self.pulse(200)
        ts = self.tools()
        tr = ts["get_track_record"].handler({})
        self.assertIn("calibration", tr)
        self.assertEqual(len(tr["recent"]), 1)
        out = ts["get_outcome"].handler({"proposal_id": pid})
        self.assertEqual(out["grade"], "A")
        missing = ts["get_outcome"].handler({"proposal_id": 999})
        self.assertIn("status", missing)

    def test_pending_outcome_reports_maturity(self):
        pid = self.dispatch("launch", [self.kit_action()], tick=100)
        self.pulse(120)
        out = self.tools()["get_outcome"].handler({"proposal_id": pid})
        self.assertEqual(out["status"], "pending")
        self.assertEqual(out["gradable_at_tick"], 160)

    def test_tools_never_raise(self):
        ts = self.tools()
        for args in (None, {}, [], "x", {"proposal_id": "abc"}, {"proposal_id": -5}, {"limit": "many"},
                     {"decision_id": 3}, {"unexpected": 1}):
            for t in ts.values():
                out = t.handler(args)
                json.dumps(out)
        self.store.close()  # broken store: still data, not exceptions
        for t in ts.values():
            out = t.handler({"proposal_id": 1})
            self.assertIn("error", out)
        self.store = Store(Path(self.tmp.name) / "t2.sqlite3")  # for tearDown


class TestEmpty(LearningTestBase):
    def test_empty_db_safe(self):
        self.assertEqual(self.loop.grade(), [])
        cal = self.loop.calibration()
        self.assertIn("launch", cal)
        self.assertTrue(all(v["n"] == 0 for v in cal.values()))
        self.assertEqual(self.loop.mine_lessons(), [])
        self.assertIsInstance(self.loop.track_record_text(), str)

    def test_without_state_or_agent_tables(self):
        store = Store(Path(self.tmp.name) / "bare.sqlite3")
        try:
            loop = LearningLoop(store, AgentMemory(store))
            self.assertEqual(loop.grade(), [])
            self.assertEqual(loop.mine_lessons(), [])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
