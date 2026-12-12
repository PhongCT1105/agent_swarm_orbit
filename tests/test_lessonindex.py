import tempfile
import unittest
from pathlib import Path

from groundseg.agent import lessonindex as li
from groundseg.agent.memory import AgentMemory
from groundseg.db import Store

CAP_A = ("The per-hour spend cap ($1.3M) has blocked the critical milestone launch more than once. Sequence "
         "spending so the milestone chain gets the hour window first.")
CAP_B = ("The rolling $1.3M hour cap blocked 6 launch filings over t3905-4001. Plan big spends around the hour "
         "window so the milestone chain gets the cap first.")
FUEL = ("Before filing any launch_transit from an orbital node, check that the vehicle has fuel_t>0; preflight "
        "rejects a vehicle with zero fuel.")
WEAR = "SunSat-1 at sso_polar wore ~2.5% health/tick at any duty cycle; repair needs a co-located fabricator."
GNC = "booster-land-v6 (gnc-41031) PASSES the booster_landing stand; the ascent program needs SECO logic."
RFP = "RFP bids above the tariff ceiling are rejected; price contracts at the listing rate."
MARKET = "Orbital compute is oversupplied (>250% of demand); beamed energy demand is only 14% saturated."


class TestTagging(unittest.TestCase):
    def test_department_keywords(self):
        self.assertIn("ops", li.tag_lesson(WEAR))
        self.assertIn("engineering", li.tag_lesson(GNC))
        self.assertIn("launch", li.tag_lesson(FUEL))
        self.assertIn("treasury", li.tag_lesson(CAP_A))
        self.assertIn("bizdev", li.tag_lesson(RFP))
        self.assertEqual(li.tag_lesson(MARKET), {"market"})
        self.assertIn("exploration", li.tag_lesson("Prospect scan of the belt found water ice."))

    def test_untagged_and_word_boundaries(self):
        self.assertEqual(li.tag_lesson("Nothing relevant here at all."), set())
        # 'cap' must not match inside identifiers or 'capacity'; 'seco' must not match 'second'
        self.assertNotIn("treasury", li.tag_lesson("Q_cap is large and capacity is fine."))
        self.assertNotIn("engineering", li.tag_lesson("Run a second transit to MEO from the parking orbit."))

    def test_primary_share_drops_incidental_mentions(self):
        tags = li.tag_lesson("gnc-1 booster landing program passes the stand with SECO; payload 18 t.")
        self.assertEqual(tags, {"engineering"})


class StoreBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "t.sqlite3")
        self.mem = AgentMemory(self.store)

    def tearDown(self):
        self.store.close()
        self._tmp.cleanup()

    def add(self, text, tick):
        return self.mem.add_lesson(text, "ev", tick=tick)


class TestSelect(StoreBase):
    def test_filters_by_department_and_merges_duplicates(self):
        a = self.add(CAP_A, 3800)
        b = self.add(CAP_B, 4030)
        w = self.add(WEAR, None)
        f = self.add(FUEL, 3700)
        treasury = li.select_lessons(self.mem, "treasury")
        self.assertEqual([p["id"] for p in treasury], [b])        # newest of the duplicate pair kept
        self.assertEqual(treasury[0]["merged_ids"], [a])
        self.assertNotIn(w, [p["id"] for p in li.select_lessons(self.mem, "treasury")])
        ops_ids = [p["id"] for p in li.select_lessons(self.mem, "ops")]
        self.assertIn(w, ops_ids)
        self.assertNotIn(f, ops_ids)

    def test_review_and_ceo_see_everything_deduped(self):
        ids = [self.add(t, i * 10) for i, t in enumerate([CAP_A, CAP_B, WEAR, FUEL, GNC, RFP, MARKET])]
        for dept in ("review", "ceo", "REVIEW"):
            got = {p["id"] for p in li.select_lessons(self.mem, dept, limit=20)}
            self.assertEqual(got, set(ids) - {ids[0]})

    def test_limit_and_recency_ranking(self):
        texts = [WEAR, "Thermal fault on the radiator loop clears after a duty cut.",
                 "Repair kits at leo_freeflyer run low; stock structural parts.",
                 "Health telemetry lags one tick behind the fault event."]
        for t, text in enumerate(texts):
            self.add(text, 100 * t)
        got = li.select_lessons(self.mem, "ops", limit=3)
        self.assertEqual(len(got), 3)
        self.assertEqual([p["created_tick"] for p in got], [300, 200, 100])

    def test_recurrence_boosts_rank(self):
        a = self.add("Hour cap blocked a launch; sequence spends around the hour window and cash.", 100)
        b = self.add("Hour cap blocked repairs; plan spends around the rolling hour window, not cash.", 110)
        d = self.add("The hour cap shrinks as cash falls, so big spend orders queue behind the rolling window.", 115)
        lone = self.add("Order price on titanium spiked; avoid spend at the open.", 120)
        got = li.select_lessons(self.mem, "treasury")
        self.assertEqual([p["id"] for p in got], [d, lone])   # re-learned topic outranks a newer one-off
        self.assertEqual(got[0]["merged_ids"], [a, b])
        self.assertGreater(got[0]["recurrence"], got[1]["recurrence"])

    def test_supervisor_keys_and_accepts_store_or_list(self):
        w = self.add(WEAR, 5)
        self.assertEqual([p["id"] for p in li.select_lessons(self.mem, "sup:leo_return")], [w])
        self.assertEqual([p["id"] for p in li.select_lessons(self.store, "ops")], [w])
        self.assertEqual(li.select_lessons([{"id": 1, "text": WEAR, "created_tick": 1}], "ops")[0]["id"], 1)
        self.assertEqual(li.select_lessons(self.mem, "ops", limit=0), [])

    def test_retired_lessons_ignored(self):
        w = self.add(WEAR, 5)
        self.mem.retire_lesson(w)
        self.assertEqual(li.select_lessons(self.mem, "ops"), [])


class TestText(StoreBase):
    def test_block_format_and_line_cap(self):
        self.add(CAP_A, 1)
        self.add(CAP_B, 2)
        self.add(WEAR + " " + "x" * 400, 3)
        self.add(FUEL, 4)
        out = li.lessons_text(self.mem, "ops")
        lines = out.splitlines()
        self.assertEqual(lines[0], "LESSONS FOR OPS (1 of 4 active):")
        self.assertTrue(lines[1].startswith("- [L3] "))
        for line in lines:
            self.assertLessEqual(len(line), li.MAX_LINE)
        tre = li.lessons_text(self.mem, "treasury").splitlines()
        self.assertIn("(merges L1)", tre[1])
        self.assertLessEqual(len(tre[1]), li.MAX_LINE)

    def test_empty(self):
        self.assertEqual(li.lessons_text(self.mem, "bizdev"), "LESSONS FOR BIZDEV (0 of 0 active):\n- none")


class TestStale(StoreBase):
    def test_superseded_and_old(self):
        a = self.add(CAP_A, 3800)
        self.add(CAP_B, 4030)
        seed = self.add(WEAR, None)
        fresh = self.add(FUEL, 4000)
        old = self.add(GNC, 1000)
        stale = li.stale_lessons(self.mem, now_tick=4100, max_age=1500)
        self.assertIn(a, stale)          # superseded by newer near-duplicate
        self.assertIn(seed, stale)       # unticked seed counts as tick 0
        self.assertIn(old, stale)
        self.assertNotIn(fresh, stale)
        self.assertEqual(li.stale_lessons(self.mem, now_tick=4100, max_age=10_000), [a])
        reasons = {r["id"]: r["reason"] for r in li.stale_report(self.mem, 4100)}
        self.assertIn("superseded", reasons[a])


if __name__ == "__main__":
    unittest.main()
