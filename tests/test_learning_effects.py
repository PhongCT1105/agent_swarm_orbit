"""Effect-based grading (did the action change the world?) and process-mistake lesson mining.

Offline only: builds on the synthetic store helpers of test_agent_learning.
"""
from __future__ import annotations

import unittest

from groundseg.agent.learning import NEV_SIGNIFICANT_USD
from tests.test_agent_learning import CID, LearningTestBase


class EffectBase(LearningTestBase):
    def duty(self, tick: int, aid: str, duty: float, source: str = "ops", proposal: bool = False) -> int:
        return self.dispatch(source, [{"kind": "set_policy", "assembly_id": aid, "duty_cycle": duty}], tick=tick,
                             proposal=proposal)

    def raw_duty(self, tick: int, aid: str, duty: float, key: str, intent: str) -> None:
        """An outbox row written by a reflex / autopilot (no decision row)."""
        self.store.outbox_put(key, tick, intent, [{"kind": "set_policy", "assembly_id": aid, "duty_cycle": duty}],
                              "pending")
        self.store.outbox_update(key, "queued", 200, {"ok": True})

    def temps(self, aid: str, series: dict[int, float], health: float = 0.9) -> None:
        for t, k in series.items():
            self.asm(t, aid, health, temp=k)


# ====================================================================== effects
class TestEffectGrading(EffectBase):
    def test_duty_cut_that_cools_is_achieved(self):
        self.temps("asm-1", {95: 338.0, 100: 338.5, 104: 336.0, 108: 333.0})
        self.duty(100, "asm-1", 0.5)
        self.receipt(102, True, "updated policy on asm-1")
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "achieved")
        self.assertEqual(g["grade"], "A")
        self.assertTrue(g["success"])
        self.assertIn("effect achieved", g["note"])

    def test_duty_cut_without_cooling_is_at_most_C(self):
        self.temps("asm-1", {95: 337.0, 100: 337.5, 105: 337.6, 110: 337.9})
        self.duty(100, "asm-1", 0.4)
        self.receipt(102, True, "updated policy on asm-1")
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "not_achieved")
        self.assertEqual(g["grade"], "C")
        self.assertFalse(g["success"])
        self.assertTrue(any("effect not achieved" in r for r in g["failure_reasons"]), g["failure_reasons"])
        # persisted (no schema change): the effect is recovered from the note
        self.assertEqual(self.loop.outcomes()[0]["effect"], "not_achieved")

    def test_duty_cut_on_cool_bus_is_unknown(self):
        self.temps("asm-1", {100: 295.5, 105: 295.5})
        self.duty(100, "asm-1", 0.3)
        self.receipt(102, True, "updated policy on asm-1")
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "unknown")
        self.assertEqual(g["grade"], "A")

    def test_duty_raise_is_not_effect_checked(self):
        self.duty(50, "asm-1", 0.3)
        self.receipt(51, True, "updated policy on asm-1")
        self.temps("asm-1", {100: 330.0, 105: 334.0})
        self.duty(100, "asm-1", 0.8)
        self.receipt(101, True, "updated policy on asm-1")
        self.pulse(170)
        g = {x["dispatch_tick"]: x for x in self.loop.grade()}[100]
        self.assertEqual(g["effect"], "unknown")
        self.assertEqual(g["grade"], "A")

    def test_cut_measured_against_previous_commanded_duty(self):
        self.duty(10, "asm-1", 0.5)
        self.receipt(11, True, "updated policy on asm-1")
        self.temps("asm-1", {100: 336.0, 106: 336.2})
        self.duty(100, "asm-1", 0.5)   # same setting re-sent: not a cut
        self.receipt(101, True, "updated policy on asm-1")
        self.pulse(170)
        g = {x["dispatch_tick"]: x for x in self.loop.grade()}[100]
        self.assertEqual(g["effect"], "unknown")

    def test_repair_effect(self):
        self.asm(100, "asm-2", 0.60)
        self.dispatch("ops", [{"kind": "repair_assembly", "assembly_id": "asm-2"}], tick=100, proposal=False)
        self.receipt(103, True, "robotic repair restored asm-2 to 85% (+25%, 15.0 kWh, 0.96t parts)")
        self.asm(110, "asm-2", 0.85)
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "achieved")
        self.assertEqual(g["grade"], "A")

    def test_repair_without_health_rise_is_not_achieved(self):
        self.asm(100, "asm-2", 0.60)
        self.dispatch("ops", [{"kind": "repair_assembly", "assembly_id": "asm-2"}], tick=100, proposal=False)
        self.receipt(103, True, "repair queued for asm-2")
        self.asm(110, "asm-2", 0.58)
        self.asm(150, "asm-2", 0.55)
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "not_achieved")
        self.assertEqual(g["grade"], "C")

    def test_deploy_kit_effect(self):
        self.dispatch("launch", [{"kind": "deploy_kit", "kit_id": "kit-9", "label": "sat"}], tick=100)
        self.receipt(102, True, "deployed kit kit-9 as 'sat' (asm-50) at leo_return", "asm-50")
        self.asm(120, "asm-50", 0.95)
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "achieved")
        self.assertEqual(g["grade"], "A")

    def test_launch_without_orbit_is_not_achieved(self):
        self.dispatch("launch", [{"kind": "launch_transit", "assembly_id": "asm-3", "destination_node": "leo_return"}],
                      tick=100)
        self.receipt(101, True, "launch_transit asm-3 queued for liftoff to leo_return")
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "not_achieved")
        self.assertEqual(g["grade"], "C")

    def test_launch_with_orbit_achieved(self):
        self.dispatch("launch", [{"kind": "launch_transit", "assembly_id": "asm-3", "destination_node": "leo_return"}],
                      tick=100)
        self.receipt(140, True, "ORBIT ACHIEVED (flt-1): Orbit achieved at T+537.0s: 191.7 x 354.8 km")
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "achieved")
        self.assertEqual(g["grade"], "A")

    def test_untracked_kind_effect_unknown(self):
        self.dispatch("engineering", [{"kind": "register_blueprint", "name": "X"}], tick=10)
        self.receipt(11, True, "registered blueprint 'X' (bp-1)")
        self.pulse(80)
        g = self.loop.grade()[0]
        self.assertEqual(g["effect"], "unknown")
        self.assertEqual(g["grade"], "A")


class TestNevSignificance(EffectBase):
    def test_small_nev_move_does_not_grade(self):
        self.dispatch("launch", [self.kit_action()], tick=100, expected_value=100_000.0)
        self.receipt(101, True, "packed payload kit 'K1' (kit-9, blueprint B, 7.8t) at earth_wallops for $1")
        self.nev(95, 4_000_000.0)
        self.nev(158, 4_000_000.0 - (NEV_SIGNIFICANT_USD - 5_000))
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertLess(g["realized_value"], 0)
        self.assertEqual(g["grade"], "A")   # below the noise floor: no value demerit

    def test_large_nev_drop_is_a_demerit_without_expected_value(self):
        self.dispatch("ops", [{"kind": "bind_site_autonomy", "assembly_id": "asm-1", "program_id": "edge-1"}],
                      tick=100, proposal=False)
        self.receipt(101, True, "bound Edge Site Autonomy 'fdir' (edge-1) to asm-1")
        self.nev(95, 4_000_000.0)
        self.nev(158, 3_894_000.0)
        self.pulse(170)
        g = self.loop.grade()[0]
        self.assertEqual(g["grade"], "B")
        self.assertIn("NEV share", g["note"])


# ====================================================================== mining
def auto_lessons(mem) -> list:
    return [les for les in mem.lessons() if "[auto:" in (les.evidence or "")]


class TestProcessLessons(EffectBase):
    def reject_proposal(self, tick: int, title: str, note: str, dept: str = "launch",
                        status: str = "gate_rejected") -> int:
        self.cycle_n += 1
        pid = self.mem.record_proposal(f"c{tick}-{1000 + self.cycle_n}", dept, title, [{"kind": "build_assembly"}],
                                       100_000.0, None, 0.6, "because", "evidence")
        self.mem.set_proposal_status(pid, status, note)
        return pid

    def reject_decision(self, tick: int, reason: str, dept: str = "ops") -> None:
        self.cycle_n += 1
        self.mem.record_decision(f"c{tick}-{1000 + self.cycle_n}-{dept}", tick, [{"kind": "set_policy"}],
                                 {"approved": False, "reasons": [reason]}, "x", None, None, None, "rejected_by_gate")

    def test_repeated_rejection_reason_becomes_lesson(self):
        self.reject_proposal(100, "Build A", "hour cap: spent $565,225 in last hour + cost $110,000 > $600,000 per hour")
        self.reject_proposal(200, "Build B", "hour cap: spent $774,423 in last hour + cost $239,480 > $900,000 per hour")
        self.reject_decision(250, "hour cap: spent $1,282,698 in last hour + cost $32,000 > $1,300,000 per hour")
        self.reject_proposal(300, "Odd one", "preflight: launch_transit assembly 'asm-4' has fuel_t=0 (tick 3700)")
        self.pulse(400)
        added = self.loop.mine_lessons(max_new=10)
        rej = [a for a in added if a["rule"] == "rejection"]
        self.assertEqual(len(rej), 1, added)
        self.assertIn("3 proposals/batches", rej[0]["text"])
        self.assertIn("hour cap", rej[0]["text"])
        self.assertIn("[auto:reject:", rej[0]["evidence"])
        self.assertEqual(self.loop.mine_lessons(max_new=10), [])   # idempotent

    def test_rejected_proposal_decision_row_not_double_counted(self):
        pid = self.reject_proposal(100, "Build A", "reserve floor breached")
        self.mem.record_decision("c100-9-launch", 100, [{"kind": "build_assembly"}],
                                 {"approved": False, "reasons": ["reserve floor breached"]},
                                 f"[CEO approved #{pid}] x", None, None, None, "rejected_by_gate")
        self.pulse(400)
        self.assertEqual(self.loop._rule_rejections(None), [])

    def test_duty_cycle_flip_flop_becomes_lesson(self):
        self.duty(100, "asm-9", 0.5, source="ops")
        self.raw_duty(102, "asm-9", 0.6, f"{CID}-reflex102-b0", "thermal reflex")
        self.duty(105, "asm-9", 0.3, source="sup:leo_return")
        self.duty(108, "asm-9", 0.4, source="ops")
        self.duty(112, "asm-9", 0.2, source="sup:leo_return")
        self.pulse(200)
        cands = self.loop._rule_duty_conflicts(None)
        self.assertEqual(len(cands), 1)
        c = cands[0]
        self.assertEqual(c["key"], "dutyflip:asm-9")
        self.assertIn("3 direction reversals", c["text"])
        self.assertIn("reflex", c["text"])
        added = self.loop.mine_lessons(max_new=10)
        self.assertIn("dutyflip:asm-9", [a["key"] for a in added])
        self.assertEqual(len(auto_lessons(self.mem)), len(added))

    def test_slow_duty_changes_are_not_a_conflict(self):
        for i, d in enumerate((0.5, 0.8, 0.4, 0.9, 0.3)):
            self.duty(100 + 50 * i, "asm-9", d)
        self.pulse(500)
        self.assertEqual(self.loop._rule_duty_conflicts(None), [])

    def test_refiled_proposal_becomes_lesson(self):
        note = "hour cap: spent $1,282,698 in last hour + cost $179,180 > $1,300,000 per hour"
        self.reject_proposal(3961, "sr2 step 2: build Starter Lifter Mk-I 'starter-sr2' at Wallops (~$179k)", note)
        self.reject_proposal(3990, "sr2 step 2 (re-file): build Starter Lifter Mk-I 'starter-sr2' at Wallops (~$179k)",
                             note)
        self.cycle_n += 1
        pid = self.mem.record_proposal(f"c4158-{1000 + self.cycle_n}", "launch",
                                       "sr2 step 2 (re-file, hour cap now clear): build Starter Lifter Mk-I "
                                       "'starter-sr2' at Wallops + top-up 4 t LOX", [], 0.0, None, 0.6, "b", "e")
        self.mem.set_proposal_status(pid, "executed", "dispatch=queued")
        self.reject_proposal(4000, "Pack ZG-Fab kit at Wallops", "other")
        self.pulse(4200)
        cands = self.loop._rule_refiles(None)
        self.assertEqual(len(cands), 1, cands)
        self.assertIn("3x", cands[0]["text"])
        self.assertIn("[auto:refile:", cands[0]["evidence"])

    def test_two_filings_are_not_a_refile_lesson(self):
        self.reject_proposal(100, "Build X at Wallops", "n")
        self.reject_proposal(110, "Build X at Wallops (re-file)", "n")
        self.pulse(200)
        self.assertEqual(self.loop._rule_refiles(None), [])


if __name__ == "__main__":
    unittest.main()
