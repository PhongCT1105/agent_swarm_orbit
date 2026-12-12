"""Recurring-lesson clustering, CEO escalation text and lesson-derived pre-dispatch checks (offline)."""
from __future__ import annotations

import random
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from groundseg.db import Store
from groundseg.agent.memory import AgentMemory
from groundseg.agent.lessonrules import (check_actions, escalation_text, lessonrule_tools, recurring_lessons,
                                         similarity)

CAP_LESSONS = [
    "The per-hour spend cap ($1.3M) has blocked the critical milestone launch more than once. Sequence spending so "
    "the milestone chain gets the hour window first, and split big batches instead of waiting.",
    "The per-hour spending cap, not cash, has been the binding constraint on the critical-path milestone launch "
    "(sr2). When cash is far above the floor, the CEO should raise the hour cap.",
    "The per-hour cap's hard bound shrinks as cash falls, so big buys queue behind the rolling 1440-tick window. "
    "Order spends strictly: the milestone-critical item first, then small deals.",
    "The rolling $1.3M hour cap blocked 6 launch filings and 4 repairs over t3905-4001. Plan big spends around the "
    "hour-window roll-off times.",
]
SECO_LESSONS = [
    "gnc-40406 on bp_starter_lifter_mk1 has no SECO logic. With light payload it holds v_r +250 m/s at full "
    "throttle, the orbit goes hyperbolic. Ascent programs must command throttle=0 once peri>=145 km and apo>=220 km.",
    "An ascent program that holds v_r>0 at full throttle with no explicit SECO overshoots to escape. Every ascent "
    "program needs a latched throttle=0 once peri>=145 km and apo>=220 km.",
]
UNRELATED = [
    "Orbital compute is oversupplied (>250% of demand capacity); beamed energy was ~14% saturated.",
    "Zero-g recipes on shipyard_core have very high gross margins with Earth-bought inputs.",
    "starter-ascent-v5-seco (gnc-41777) PASSES the stand at 18 t payload; keep cargo at or under 18 t.",
]


class FakeState:
    def __init__(self, assets=None, snap=None):
        self._assets = assets or {}
        self._snap = snap

    def asset_latest(self):
        return self._assets

    def cached_snapshot(self):
        return self._snap


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        self.mem = AgentMemory(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add(self, texts, start_tick=100):
        return [self.mem.add_lesson(t, "test", start_tick + i) for i, t in enumerate(texts)]


class RecurringLessonsTest(_Base):
    def test_clusters_cap_and_seco_but_not_unrelated(self):
        unrelated = self.add(UNRELATED[:2])
        cap = self.add(CAP_LESSONS)
        seco = self.add(SECO_LESSONS)
        self.add(UNRELATED[2:])
        clusters = recurring_lessons(self.store)
        self.assertEqual([c["ids"] for c in clusters], [cap, seco])
        top = clusters[0]
        self.assertEqual(top["count"], 4)
        self.assertEqual(top["topic"], "spend_cap")
        self.assertIn("set_spending_limits", top["suggested_decision"])
        self.assertEqual(clusters[1]["topic"], "seco")
        for c in clusters:
            self.assertTrue(set(c) >= {"ids", "count", "summary", "suggested_decision"})
            self.assertFalse(set(c["ids"]) & set(unrelated))

    def test_accepts_agent_memory_and_skips_retired(self):
        ids = self.add(SECO_LESSONS)
        self.assertEqual(recurring_lessons(self.mem)[0]["ids"], ids)
        self.mem.retire_lesson(ids[0])
        self.assertEqual(recurring_lessons(self.store), [])

    def test_text_similarity_clusters_without_a_topic(self):
        a = "Cryo propellant parked at leo_return boils off to zero within about 70 ticks; never rely on residual."
        b = "Cryo propellant parked at leo_return boils off to zero within 70 ticks, so never rely on the residual."
        ids = self.add([a, b, UNRELATED[0]])
        self.assertGreaterEqual(similarity(a, b), 0.55)
        clusters = recurring_lessons(self.store)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(clusters[0]["ids"], ids[:2])
        self.assertIsNone(clusters[0]["topic"])
        self.assertIn(f"L{ids[1]}", clusters[0]["suggested_decision"])

    def test_empty_and_bad_inputs(self):
        self.assertEqual(recurring_lessons(self.store), [])
        self.assertEqual(recurring_lessons(None), [])
        self.assertEqual(recurring_lessons(object()), [])
        self.assertEqual(escalation_text(self.store), "")


class EscalationTextTest(_Base):
    def test_text_is_bounded_and_names_ids(self):
        cap = self.add(CAP_LESSONS)
        self.add(SECO_LESSONS)
        txt = escalation_text(self.store)
        self.assertTrue(txt.startswith("RECURRING LESSONS (decide this cycle): "))
        self.assertLess(len(txt), 500)
        self.assertIn(",".join(f"L{i}" for i in cap), txt)
        self.assertIn("set_spending_limits", txt)

    def test_many_clusters_stay_under_limit(self):
        rnd = random.Random(7)
        for k in range(12):
            t = " ".join("".join(rnd.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(7)) for _ in range(8))
            self.add([t, t + " Seen again."])
        self.assertEqual(len(recurring_lessons(self.store)), 12)
        txt = escalation_text(self.store)
        self.assertTrue(txt.startswith("RECURRING LESSONS"))
        self.assertLess(len(txt), 500)
        self.assertIn("more", txt)

    def test_long_id_list_is_shortened(self):
        self.add([CAP_LESSONS[k % 4] + f" Seen {k}." for k in range(30)])
        txt = escalation_text(self.store)
        self.assertIn("+25 more", txt)
        self.assertLess(len(txt), 500)


class CheckActionsTest(unittest.TestCase):
    def setUp(self):
        self.state = FakeState(
            assets={"asm-1": {"node_id": "leo_return", "fuel_t": 0.0},
                    "asm-2": {"node_id": "leo_return", "fuel_t": 5.0},
                    "asm-3": {"node_id": "earth_wallops", "fuel_t": 0.0},
                    "asm-4": {"node_id": "leo_return", "fuel_t": 0.0}},
            snap={"inventories": {"leo_return": {"metals": 6.0, "lox": 0.0},
                                  "meo_ring": {"lox": 4.0, "lh2": 1.0}}})

    def test_launch_from_orbit_needs_fuel(self):
        r = check_actions([{"kind": "launch_transit", "assembly_id": "asm-1", "destination_node": "earth"}],
                          self.state)
        self.assertEqual(len(r), 1)
        self.assertIn("fuel_t=0", r[0])
        self.assertEqual(check_actions([{"kind": "launch_transit", "assembly_id": "asm-2"}], self.state), [])
        self.assertEqual(check_actions([{"kind": "launch_transit", "assembly_id": "asm-3"}], self.state), [])
        self.assertEqual(check_actions([{"kind": "launch_transit", "assembly_id": "unknown"}], self.state), [])

    def test_refuel_earlier_in_batch_clears_launch(self):
        acts = [{"kind": "refuel_assembly", "assembly_id": "asm-1", "from_assembly_id": "asm-2", "lox_tonnes": 1},
                {"kind": "launch_transit", "assembly_id": "asm-1", "destination_node": "earth"}]
        self.assertEqual(check_actions(acts, self.state), [])
        # A refuel from an empty source is blocked and does not clear the launch.
        acts[0]["from_assembly_id"] = "asm-4"
        r = check_actions(acts, self.state)
        self.assertEqual(len(r), 2)

    def test_duty_cycle_bounds(self):
        ok = [{"kind": "set_policy", "assembly_id": "asm-2", "duty_cycle": v} for v in (0, 0.5, 1, "0.7")]
        self.assertEqual(check_actions(ok, self.state), [])
        bad = [{"kind": "set_policy", "assembly_id": "asm-2", "duty_cycle": v} for v in (-0.1, 1.2, "x", None)]
        self.assertEqual(len(check_actions(bad, self.state)), 4)
        self.assertEqual(check_actions([{"kind": "set_policy", "assembly_id": "asm-2", "mode": "idle"}],
                                       self.state), [])

    def test_refuel_needs_propellant_on_site(self):
        r = check_actions([{"kind": "refuel_assembly", "assembly_id": "asm-1", "lox_tonnes": 1}], self.state)
        self.assertEqual(len(r), 1)
        self.assertIn("leo_return", r[0])
        st = FakeState(assets={"asm-9": {"node_id": "meo_ring", "fuel_t": 0.0}},
                       snap={"inventories": {"meo_ring": {"lox": 4.0, "lh2": 1.0}}})
        self.assertEqual(check_actions([{"kind": "refuel_assembly", "assembly_id": "asm-9", "lox_tonnes": 1,
                                         "lh2_tonnes": 0.2}], st), [])
        self.assertEqual(len(check_actions([{"kind": "refuel_assembly", "assembly_id": "asm-9",
                                             "lch4_tonnes": 1}], st)), 1)
        # Earth pads are never checked; unknown inventory is skipped.
        self.assertEqual(check_actions([{"kind": "refuel_assembly", "assembly_id": "asm-3", "lox_tonnes": 9}],
                                       self.state), [])
        self.assertEqual(check_actions([{"kind": "refuel_assembly", "assembly_id": "asm-1", "lox_tonnes": 1}],
                                       FakeState(assets={"asm-1": {"node_id": "leo_return"}}, snap=None)), [])

    def test_refuel_source_must_be_co_located(self):
        st = FakeState(assets={"a": {"node_id": "leo_return", "fuel_t": 0}, "b": {"node_id": "meo_ring",
                                                                                  "fuel_t": 3}})
        r = check_actions([{"kind": "refuel_assembly", "assembly_id": "a", "from_assembly_id": "b"}], st)
        self.assertEqual(len(r), 1)
        self.assertIn("co-located", r[0])

    def test_never_raises(self):
        class Boom:
            def asset_latest(self):
                raise RuntimeError("db down")

            def cached_snapshot(self):
                raise RuntimeError("db down")
        acts = [{"kind": "launch_transit", "assembly_id": "asm-1"}, "junk", None,
                {"kind": "set_policy", "duty_cycle": 2}]
        self.assertEqual(len(check_actions(acts, Boom())), 1)
        self.assertEqual(check_actions(None, None), [])
        self.assertEqual(check_actions(42, None), [])
        self.assertEqual(check_actions([{"kind": "launch_transit", "assembly_id": "asm-1"}],
                                       FakeState(assets={"asm-1": "not-a-dict"})), [])


class ToolTest(_Base):
    def test_tool_spec(self):
        cap = self.add(CAP_LESSONS)
        tools = lessonrule_tools(SimpleNamespace(store=self.store, state=FakeState()))
        self.assertEqual([t.name for t in tools], ["recurring_lessons"])
        out = tools[0].handler({})
        self.assertEqual(out["clusters"][0]["ids"], cap)
        self.assertTrue(out["escalation"].startswith("RECURRING LESSONS"))
        self.assertFalse(tools[0].input_schema["additionalProperties"])
        self.assertIn("error", tools[0].handler("bad"))


if __name__ == "__main__":
    unittest.main()


class TestSpotOffEarth(unittest.TestCase):
    def test_spot_trade_off_earth_blocked_on_earth_allowed(self):
        from groundseg.agent.lessonrules import check_actions
        r = check_actions([{"kind": "spot_trade", "node_id": "leo_return", "commodity": "lox", "delta_tonnes": 21}], None)
        self.assertEqual(len(r), 1)
        self.assertIn("post_market_order", r[0])
        self.assertEqual(check_actions([{"kind": "spot_trade", "node_id": "earth_wallops", "commodity": "lox",
                                         "delta_tonnes": 21}], None), [])
