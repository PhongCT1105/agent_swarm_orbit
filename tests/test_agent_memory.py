import tempfile
import time
import unittest
from pathlib import Path

from groundseg.agent.memory import SEED_LESSONS, AgentMemory, Lesson
from groundseg.db import Store


class AgentMemoryTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "t.sqlite3")
        self.mem = AgentMemory(self.store)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()


class TestAgentMemory(AgentMemoryTestBase):
    def test_seed_is_idempotent(self):
        self.assertEqual(len(SEED_LESSONS), 5)
        self.assertEqual(self.mem.seed_default_lessons(), 5)
        self.assertEqual(self.mem.seed_default_lessons(), 0)
        lessons = self.mem.lessons()
        self.assertEqual(len(lessons), 5)
        self.assertIsInstance(lessons[0], Lesson)
        self.assertEqual(lessons[0].text, SEED_LESSONS[0][0])
        self.assertEqual(lessons[0].evidence, SEED_LESSONS[0][1])

    def test_retire_lesson(self):
        lid = self.mem.add_lesson("pads are slow", "receipt tick 5", tick=5)
        self.assertIn(lid, [l.id for l in self.mem.lessons()])
        self.assertTrue(self.mem.retire_lesson(lid))
        self.assertNotIn(lid, [l.id for l in self.mem.lessons()])
        self.assertFalse(self.mem.retire_lesson(lid))

    def test_decision_roundtrip(self):
        self.mem.record_decision("c1", 10, [{"kind": "a"}], {"ok": True}, "first", 1.0, 0.5, "c1-b0", "queued")
        self.mem.record_decision("c2", 20, [{"kind": "b"}, {"kind": "c"}], {"ok": False, "reasons": ["x"]},
                                 "second", None, None, None, "rejected_by_gate")
        d = self.mem.recent_decisions(1)[0]
        self.assertEqual(d["cycle_id"], "c2")
        self.assertIsInstance(d["actions"], list)
        self.assertEqual(d["actions"][1], {"kind": "c"})
        self.assertIsInstance(d["verdict"], dict)
        self.assertEqual(d["verdict"]["reasons"], ["x"])
        self.assertEqual(d["status"], "rejected_by_gate")
        self.assertEqual(len(self.mem.recent_decisions()), 2)

    def test_spend_window(self):
        now = time.time()
        self.mem.record_spend(1, 100.0, "test_stand:sunsat", now=now - 4000)
        self.mem.record_spend(2, 200.0, "launch", now=now - 10)
        self.assertEqual(self.mem.spent_since(now - 3600), 200.0)
        self.assertEqual(self.mem.total_spent("test_stand"), 100.0)
        self.assertEqual(self.mem.total_spent(), 300.0)

    def test_llm_total(self):
        self.assertEqual(self.mem.llm_spend_total(), 0.0)
        self.mem.record_llm_usage("c1", "claude-opus-5-5", 1000, 100, 0, 0, 0.5)
        self.mem.record_llm_usage("c1", "claude-opus-5-5", 500, 50, 10, 10, 0.25)
        self.assertAlmostEqual(self.mem.llm_spend_total(), 0.75)

    def test_watches(self):
        wid = self.mem.add_watch("cash < 1e6", "check reserve", tick=3)
        ws = self.mem.watches()
        self.assertEqual(len(ws), 1)
        self.assertEqual(ws[0]["id"], wid)
        self.assertEqual(ws[0]["condition"], "cash < 1e6")
        self.mem.close_watch(wid)
        self.assertEqual(self.mem.watches(), [])
        self.assertEqual(len(self.mem.watches(active_only=False)), 1)

    def test_cycle_reports(self):
        self.mem.record_cycle_report("c1", 10, "cadence", "did a", 0.1)
        self.mem.record_cycle_report("c2", 30, "event", "did b", 0.2)
        reps = self.mem.cycle_reports()
        self.assertEqual([r["cycle_id"] for r in reps], ["c2", "c1"])
        self.assertEqual(reps[0]["report"], "did b")


class TestOrganizationMemory(AgentMemoryTestBase):
    def test_proposal_roundtrip_and_status_filter(self):
        p1 = self.mem.record_proposal("c1", "ops", "repair sats", [{"kind": "repair"}], 1000.0, 5000.0, 0.7,
                                      "keep sats alive", "telemetry tick 10")
        p2 = self.mem.record_proposal("c1", "finance", "hold cash", [], 0.0, None, None, "wait", "")
        p3 = self.mem.record_proposal("c2", "ops", "launch", [{"kind": "launch"}, {"kind": "x"}], 2.5e5, 3e5, 0.4,
                                      "growth", "market")
        allp = self.mem.proposals()
        self.assertEqual([p["id"] for p in allp], [p3, p2, p1])
        self.assertEqual(allp[0]["actions"], [{"kind": "launch"}, {"kind": "x"}])
        self.assertEqual(allp[0]["status"], "proposed")
        self.assertIsNone(allp[1]["expected_value"])
        self.assertEqual([p["id"] for p in self.mem.proposals(cycle_id="c1")], [p2, p1])

        self.mem.set_proposal_status(p1, "approved", "fits budget")
        self.mem.set_proposal_status(p3, "gate_rejected")
        approved = self.mem.proposals(status="approved")
        self.assertEqual([p["id"] for p in approved], [p1])
        self.assertEqual(approved[0]["status_note"], "fits budget")
        self.assertEqual([p["id"] for p in self.mem.proposals(status="proposed")], [p2])
        self.assertEqual(self.mem.proposals(cycle_id="c2", status="gate_rejected")[0]["id"], p3)
        self.assertEqual(len(self.mem.proposals(limit=1)), 1)

    def test_department_budget_and_history(self):
        self.assertEqual(self.mem.department_budget("ops"), 0.0)
        self.mem.set_department_budget("ops", 100000.0, "initial")
        self.mem.set_department_budget("ops", 150000.0, "good results")
        self.mem.set_department_budget("research", 5000.0, "test stand")
        self.assertEqual(self.mem.department_budget("ops"), 150000.0)
        self.assertEqual(self.mem.department_budget("research"), 5000.0)
        hist = self.mem.budget_history("ops")
        self.assertEqual([h["amount"] for h in hist], [150000.0, 100000.0])
        self.assertEqual(hist[0]["reason"], "good results")
        self.assertEqual(hist[0]["previous"], 100000.0)
        self.assertEqual(len(self.mem.budget_history()), 3)
        self.assertEqual(len(self.mem.budget_history(limit=1)), 1)

    def test_department_llm_spend(self):
        self.assertEqual(self.mem.department_llm_spend(), 0.0)
        self.mem.record_department_llm("ops", 0.5)
        self.mem.record_department_llm("ops", 0.25)
        self.mem.record_department_llm("finance", 1.0)
        self.assertAlmostEqual(self.mem.department_llm_spend("ops"), 0.75)
        self.assertAlmostEqual(self.mem.department_llm_spend("finance"), 1.0)
        self.assertEqual(self.mem.department_llm_spend("research"), 0.0)
        self.assertAlmostEqual(self.mem.department_llm_spend(), 1.75)

    def test_memo_board_all_messages(self):
        m1 = self.mem.post_message("ceo", "all", "freeze spending", cycle_id="c1")
        m2 = self.mem.post_message("finance", "ops", "budget cut")
        m3 = self.mem.post_message("ops", "finance", "need more")
        ops = self.mem.messages_for("ops")
        self.assertEqual([m["id"] for m in ops], [m2, m1])
        self.assertEqual(ops[1]["body"], "freeze spending")
        self.assertEqual(ops[1]["cycle_id"], "c1")
        self.assertEqual(ops[0]["from_dept"], "finance")
        self.assertEqual([m["id"] for m in self.mem.messages_for("finance")], [m3, m1])
        self.assertEqual([m["id"] for m in self.mem.messages_for("research")], [m1])
        self.assertEqual(len(self.mem.messages_for("ops", limit=1)), 1)


if __name__ == "__main__":
    unittest.main()
