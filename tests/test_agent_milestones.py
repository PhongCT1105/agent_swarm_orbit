"""Tests for the milestone tracker (orbit, escape, safe return, sustained industry...). Offline only.

Shapes mirror real rows from the live stores: leaderboard ``{"tick", "leaderboard": [{"rank", "score": {...}}]}``,
receipts like ``ORBIT ACHIEVED (flt-...)``, ``deployed kit kit-... as 'x' (asm-...) at sso_polar``, logistics events
``asm-... arrived at meo_ring from leo_return (...)`` and flight_playback packets."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from groundseg.agent.milestones import LADDER, MilestoneTracker, milestone_text, milestone_tools
from groundseg.agent.state import GameState
from groundseg.db import Store

US = "co-38349"


class NoNetworkClient:
    def __getattr__(self, name):
        raise AssertionError(f"milestone tracker must not call the client ({name})")


def score(cid: str, name: str, nev: float = 4_000_000.0, **kw) -> dict:
    s = {"company_id": cid, "name": name, "net_economic_value": nev, "earth_orbit_achieved": False,
         "vacuum_shipyard_deployed": False, "booster_recovered_count": 0, "physical_off_earth_assets_value": 0.0,
         "contracts_completed": 0, "rfp_wins": 0, "consortium_wins": 0, "beamed_power_revenue_usd": 0.0,
         "orbital_compute_revenue_usd": 0.0, "utility_revenue": 0.0, "assembly_count": 1}
    s.update(kw)
    return s


def leaderboard(tick: int = 2990) -> dict:
    return {"tick": tick, "leaderboard": [
        {"rank": 1, "score": score("co-1", "Banjo", 38e6, earth_orbit_achieved=True, contracts_completed=3,
                                   physical_off_earth_assets_value=3.7e6, booster_recovered_count=4)},
        {"rank": 2, "score": score("co-2", "Ad Astra", 6.3e6, earth_orbit_achieved=True,
                                   vacuum_shipyard_deployed=True, physical_off_earth_assets_value=1e6)},
        {"rank": 3, "score": score("co-3", "Idle Co", 4.1e6)},
        {"rank": 35, "score": score(US, "SpaceY", 4.08e6)},
    ]}


def compact_snapshot(**assemblies) -> dict:
    asms = assemblies or {
        "asm-38830": {"assembly_id": "asm-38830", "label": "lv-geolifter-k3-pilot1", "node_id": "earth_wallops",
                      "blueprint_id": "bp-38821", "fuel_lox_t": 0.0, "fuel_lch4_t": 0.0, "fuel_lh2_t": 0.0,
                      "fuel_rp1_t": 0.0, "flight_programs": {}, "health": 1.0, "in_transit": False}}
    return {"tick": 2980, "company_id": US, "home_spaceport_id": "earth_wallops", "assemblies": asms,
            "flight_software": {"gnc-39080": {"id": "gnc-39080", "name": "geolifter-ascent-v2", "phase": "ascent"}},
            "payload_kits": {"kit-38697": {"id": "kit-38697", "label": "G1-pilot-1", "node_id": "earth_wallops",
                                           "blueprint_name": "SunSat-G1", "dry_mass_t": 7.8}},
            "score": score(US, "SpaceY", 4.08e6), "team": {"submission": None}, "submissions_locked": False}


CATALOG = {"nodes": [
    {"id": "earth", "kind": "surface", "body_id": "earth", "orbital_elements": {"parent": "earth", "a": 6378.0}},
    {"id": "leo_return", "kind": "orbital", "body_id": "earth", "orbital_elements": {"parent": "earth", "a": 6778.0}},
    {"id": "sso_polar", "kind": "orbital", "body_id": "earth", "orbital_elements": {"parent": "earth", "a": 6998.0}},
    {"id": "meo_ring", "kind": "orbital", "body_id": "earth", "orbital_elements": {"parent": "earth", "a": 26578.0}},
    {"id": "lunar_gateway", "kind": "orbital", "body_id": "earth",
     "orbital_elements": {"parent": "earth_moon_l1", "a": 326400.0}},
    {"id": "llo_depot", "kind": "orbital", "body_id": "moon", "orbital_elements": {"parent": "moon", "a": 1837.4}},
]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "gs.sqlite3")
        self.state = GameState(self.store, NoNetworkClient())
        self.seq = 0

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def packet(self, tick: int, kind: str, data: dict) -> None:
        self.seq += 1
        self.store.ingest(9, [{"seq": self.seq, "tick": tick, "kind": kind, "data": data}])

    def receipt(self, tick: int, summary: str, ok: bool = True, created_id: str = "") -> None:
        self.packet(tick, "action_receipt", {"ok": ok, "summary": summary, "created_id": created_id, "tick": tick})

    def event(self, tick: int, message: str, category: str = "logistics") -> None:
        self.packet(tick, "event", {"severity": "info", "category": category, "message": message})

    def flight(self, tick: int, fid: str, phase: str, outcome: str = "success", **kw) -> None:
        d = {"id": fid, "tick": tick, "assembly_id": "asm-1", "phase": phase, "outcome": outcome,
             "diagnostic": "", "from_node": "earth_wallops", "to_node": "leo_return"}
        d.update(kw)
        self.packet(tick, "flight_playback", d)

    def tracker(self) -> MilestoneTracker:
        return MilestoneTracker(self.store, self.state, company_id=US)

    def by_key(self, st: dict) -> dict:
        return {m["key"]: m for m in st["milestones"]}


class LadderTests(unittest.TestCase):
    def test_ladder_covers_event_milestones(self):
        keys = [m.key for m in LADDER]
        for k in ("first_orbit", "escape", "safe_return", "sustained_industry"):
            self.assertIn(k, keys)
        self.assertEqual(keys[0], "first_orbit")
        self.assertEqual(len(keys), len(set(keys)))
        for m in LADDER:
            self.assertTrue(m.steps, m.key)


class EmptyStoreTests(Base):
    def test_empty_store_does_not_raise_and_points_at_orbit(self):
        st = self.tracker().status()
        self.assertEqual(st["achieved"], [])
        self.assertEqual(st["next"]["key"], "first_orbit")
        self.assertTrue(st["next"]["steps"])
        self.assertLessEqual(len(self.tracker().text()), 800)


class OursTests(Base):
    def test_pre_orbit_progress_lists_missing_prereqs(self):
        self.store.snapshot("state_snapshots", 2980, "telemetry_compact", compact_snapshot())
        self.store.snapshot("market_snapshots", 2990, "leaderboard", leaderboard())
        st = self.tracker().status()
        self.assertNotIn("first_orbit", st["achieved"])
        nxt = st["next"]
        self.assertEqual(nxt["key"], "first_orbit")
        prog = nxt["progress"]
        self.assertEqual(prog["launcher_on_pad"], "asm-38830")
        self.assertFalse(prog["fueled"])
        self.assertTrue(prog["ascent_program_uploaded"])
        self.assertFalse(prog["ascent_program_bound"])
        self.assertEqual(prog["payload_kits_on_ground"], ["kit-38697"])
        text = " ".join(s["step"] for s in nxt["steps"])
        self.assertIn("refuel_assembly", text)
        self.assertIn("bind_flight_software", text)
        self.assertIn("launch_transit", text)
        # steps are tagged with an owning department
        self.assertTrue(all(s.get("dept") for s in nxt["steps"]))

    def test_orbit_from_receipt_even_without_leaderboard(self):
        self.receipt(787, "ORBIT ACHIEVED (flt-37334): Orbit achieved at T+532.0s: 152.0 x 208.5 km", True,
                     "trn-37335")
        st = self.tracker().status()
        m = self.by_key(st)["first_orbit"]
        self.assertTrue(m["achieved"])
        self.assertEqual(m["tick"], 787)
        self.assertIn("flt-37334", m["evidence"])
        self.assertNotEqual(st["next"]["key"], "first_orbit")

    def test_failed_receipt_is_not_evidence(self):
        self.receipt(10, "ORBIT ACHIEVED? no: launch scrubbed", False)
        self.assertFalse(self.by_key(self.tracker().status())["first_orbit"]["achieved"])

    def test_orbit_from_leaderboard_flag(self):
        lb = leaderboard()
        lb["leaderboard"][-1]["score"]["earth_orbit_achieved"] = True
        self.store.snapshot("market_snapshots", 2990, "leaderboard", lb)
        self.assertIn("first_orbit", self.tracker().status()["achieved"])

    def test_deploy_high_orbit_escape_from_receipts_and_events(self):
        self.store.snapshot("state_snapshots", 1, "catalog", CATALOG)
        self.receipt(787, "ORBIT ACHIEVED (flt-1): Orbit achieved", True)
        self.receipt(789, "deployed kit kit-37332 as 'Repair-1' (asm-37338) at sso_polar", True, "asm-37338")
        self.event(2335, "asm-38468 arrived at meo_ring from leo_return (0.0t cargo, 0 kits)")
        st = self.tracker().status()
        k = self.by_key(st)
        self.assertTrue(k["off_earth_infrastructure"]["achieved"])
        self.assertTrue(k["high_orbit"]["achieved"])
        self.assertFalse(k["escape"]["achieved"])
        self.event(2400, "asm-38468 arrived at lunar_gateway from meo_ring (0.0t cargo, 0 kits)")
        k = self.by_key(self.tracker().status())
        self.assertTrue(k["escape"]["achieved"])
        self.assertIn("lunar_gateway", k["escape"]["evidence"])

    def test_escape_without_catalog_uses_default_earth_orbit_set(self):
        self.event(50, "asm-9 arrived at llo_depot from leo_return (1.0t cargo, 0 kits)")
        self.assertTrue(self.by_key(self.tracker().status())["escape"]["achieved"])

    def test_flights_give_booster_recovery_safe_return_and_landing(self):
        self.flight(100, "flt-a", "ascent", booster_recovered=True)
        self.flight(200, "flt-b", "atmospheric_reentry")
        self.flight(300, "flt-c", "powered_descent", outcome="crash")
        k = self.by_key(self.tracker().status())
        self.assertTrue(k["first_orbit"]["achieved"])          # ascent success == orbit
        self.assertTrue(k["booster_recovery"]["achieved"])
        self.assertTrue(k["safe_return"]["achieved"])
        self.assertEqual(k["safe_return"]["tick"], 200)
        self.assertFalse(k["surface_landing"]["achieved"])

    def test_sustained_industry_from_revenue(self):
        lb = leaderboard()
        lb["leaderboard"][-1]["score"]["utility_revenue"] = 22211.0
        self.store.snapshot("market_snapshots", 2990, "leaderboard", lb)
        k = self.by_key(self.tracker().status())
        self.assertTrue(k["sustained_industry"]["achieved"])
        self.assertIn("utility_revenue", k["sustained_industry"]["evidence"])


class RivalTests(Base):
    def test_rival_counts_and_leaders(self):
        self.store.snapshot("market_snapshots", 2990, "leaderboard", leaderboard())
        st = self.tracker().status()
        k = self.by_key(st)
        self.assertEqual(k["first_orbit"]["rivals_with"], 2)
        self.assertEqual(k["vacuum_shipyard"]["rivals_with"], 1)
        self.assertEqual(k["booster_recovery"]["rivals_with"], 1)
        self.assertEqual(k["sustained_industry"]["rivals_with"], 1)
        self.assertIsNone(k["escape"]["rivals_with"])          # not public
        self.assertEqual(st["rivals"]["companies"], 3)
        self.assertEqual(st["us"]["rank"], 35)
        self.assertEqual(st["rivals"]["leaders"][0]["name"], "Banjo")
        self.assertIn("first_orbit", st["rivals"]["leaders"][0]["milestones"])
        # nobody behind us on orbit means we are behind 2 rivals
        self.assertIn("2/3", self.tracker().text())


class SubmissionTests(Base):
    def test_submission_missing_is_flagged(self):
        self.store.snapshot("state_snapshots", 2980, "telemetry_compact", compact_snapshot())
        st = self.tracker().status()
        self.assertFalse(st["submission"]["complete"])
        self.assertIn("SUBMISSION", self.tracker().text())

    def test_submission_complete(self):
        snap = compact_snapshot()
        snap["team"]["submission"] = {"github_repo_url": "https://github.com/x/y", "video_url": "https://y",
                                      "complete": True}
        self.store.snapshot("state_snapshots", 2980, "telemetry_compact", snap)
        st = self.tracker().status()
        self.assertTrue(st["submission"]["complete"])
        self.assertNotIn("SUBMISSION", self.tracker().text())


class ToolTests(Base):
    def test_tool_spec_and_never_raises(self):
        tools = milestone_tools(self.tracker())
        self.assertEqual([t.name for t in tools], ["milestone_status"])
        t = tools[0]
        self.assertFalse(t.input_schema["additionalProperties"])
        out = t.handler({})
        self.assertIn("next", out)
        json.dumps(out)
        self.assertIn("error", t.handler("not a dict"))

    def test_tool_survives_broken_store(self):
        tr = self.tracker()
        self.store.close()
        out = milestone_tools(tr)[0].handler({})
        self.assertIn("error", out)
        self.assertIsInstance(milestone_text(tr), str)

    def test_text_is_short_with_full_data(self):
        self.store.snapshot("state_snapshots", 1, "catalog", CATALOG)
        self.store.snapshot("state_snapshots", 2980, "telemetry_compact", compact_snapshot())
        self.store.snapshot("market_snapshots", 2990, "leaderboard", leaderboard())
        for i in range(30):
            self.receipt(100 + i, f"deployed kit kit-{i} as 'x{i}' (asm-{i}) at sso_polar", True)
        txt = milestone_text(self.tracker())
        self.assertLessEqual(len(txt), 800)
        self.assertIn("MILESTONES", txt)
        self.assertIn("NEXT", txt)


if __name__ == "__main__":
    unittest.main()
