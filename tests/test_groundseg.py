"""Offline test-suite (stdlib unittest):  python -m unittest discover -s tests"""
import json
import math
import tempfile
import unittest
from pathlib import Path

from groundseg.astro.kepler import load_ephemeris, norm, sub
from groundseg.astro.lambert import lambert
from groundseg.astro.launch import achieved_inclination, solve_azimuth
from groundseg.astro.transfer import porkchop
from groundseg.daemon.control import FirstOrbitMission, propellant_requirements
from groundseg.db import Store
from groundseg.twin.rk4 import FlightSim, SimConfig, Vehicle, orbit_elements
from groundseg.twin.vm import load_program, validate

FX = Path(__file__).parent / "fixtures"
SW = Path(__file__).parent.parent / "groundseg" / "flightsw"
CAT = json.loads((FX / "catalog_tick426.json").read_text())
BP = json.loads((FX / "bp_starter_lifter_mk1.json").read_text())
VB = next(s for s in CAT["earth_spaceports"] if s["id"] == "earth_vandenberg")


class TestEphemeris(unittest.TestCase):
    def test_matches_catalog_state_vectors(self):
        eph = load_ephemeris(CAT)
        th = CAT["sim_hours"]
        limits = {"sun": 1.0, "earth": 500.0, "moon": 5000.0}
        for n in CAT["nodes"]:
            if n["id"].startswith("earth_") or n["id"].startswith("jupiter") or n["id"] == "sel1_sentinel":
                continue
            p, _ = eph.node_state(n["id"], th)
            err = norm(sub(p, tuple(n["state_vector"]["pos_km"])))
            body = eph.central_body(n["id"]) if n["id"] not in ("earth", "moon") else n["id"]
            lim = 1.0 if body in ("sun", "mars") else (8000.0 if n["kind"] == "surface" or "eml" in n["id"] or n["id"] in ("earth", "moon") else 500.0)
            self.assertLess(err, lim, n["id"])


class TestLambert(unittest.TestCase):
    def test_propagates_to_target(self):
        mu = 398600.4418
        r1, r2 = (7000.0, 0.0, 0.0), (0.0, 0.0, -9000.0)
        v1, v2 = lambert(r1, r2, 3000.0, mu)
        # verify with a fine RK4 two-body propagation
        r, v, dt = list(r1), list(v1), 1.0
        def acc(p):
            k = -mu / norm(tuple(p)) ** 3
            return [k * x for x in p]
        for _ in range(3000):
            a1 = acc(r); rv = [r[i] + 0.5 * dt * v[i] for i in range(3)]; vv = [v[i] + 0.5 * dt * a1[i] for i in range(3)]
            a2 = acc(rv); r = [r[i] + dt * vv[i] for i in range(3)]; v = [v[i] + dt * a2[i] for i in range(3)]
        self.assertLess(norm(sub(tuple(r), r2)), 5.0)


class TestLaunch(unittest.TestCase):
    def test_vandenberg_azimuths(self):
        s = solve_azimuth(VB, "leo_return")
        self.assertTrue(VB["min_azimuth_deg"] < s.launch_azimuth_deg < VB["max_azimuth_deg"])
        self.assertAlmostEqual(s.achieved_inc_deg, 51.64, places=2)
        s2 = solve_azimuth(VB, "sso_polar")
        self.assertAlmostEqual(s2.launch_azimuth_deg, 189.3, delta=0.1)  # server flight flt-37302 used 189.3
        self.assertAlmostEqual(achieved_inclination(34.742, s2.launch_azimuth_deg), 97.6, places=2)


class TestTransfer(unittest.TestCase):
    def test_leo_to_moon_is_sane(self):
        # LEO phase at the tick boundary drives ejection cost: search a full phase cycle
        p = porkchop(load_ephemeris(CAT), "leo_return", "llo_depot", 426, 40, 1)
        self.assertIsNotNone(p)
        self.assertTrue(2.9 < p.dv_depart_kms < 3.6)
        self.assertTrue(1.0 <= p.tof_hours <= 200000.0)


class TestVM(unittest.TestCase):
    def test_flight_software_compiles(self):
        for f in ("ascent.py", "booster_landing.py"):
            self.assertEqual(validate((SW / f).read_text()), [], f)

    def test_rejects_forbidden_constructs(self):
        bad = "def step(telem, mem):\n    x = None\n    if x is None:\n        pass\n    return {}\n"
        self.assertTrue(any("Is" in p for p in validate(bad)))
        self.assertTrue(validate("def step(telem, mem):\n    try:\n        pass\n    except:\n        pass\n"))
        self.assertTrue(validate("def step(telem, mem):\n    a = 1\n    a //= 2\n    return {}\n"))


class TestTwin(unittest.TestCase):
    def test_vis_viva(self):
        mu, R = 3.986004418e14, 6371e3
        r = R + 200e3
        apo, peri, e = orbit_elements(r, 0.0, math.sqrt(mu / r), mu, R)
        self.assertAlmostEqual(apo, 200e3, delta=1.0)
        self.assertLess(e, 1e-9)

    def test_nominal_ascent_and_booster(self):
        az = solve_azimuth(VB, "leo_return").launch_azimuth_deg
        sim = FlightSim(Vehicle.from_blueprint(BP), SimConfig(VB, az))
        r = sim.run_ascent(load_program((SW / "ascent.py").read_text()),
                           load_program((SW / "booster_landing.py").read_text()))
        self.assertEqual(r.outcome, "success", r.diagnostic)
        self.assertGreaterEqual(r.periapsis_m, 180e3)
        self.assertLess(r.apoapsis_m, 4 * 220e3)
        self.assertEqual(r.booster.outcome, "success", r.booster.diagnostic)


class TestStore(unittest.TestCase):
    def test_idempotent_ingest_and_cursor(self):
        with tempfile.TemporaryDirectory() as d:
            s = Store(Path(d) / "t.db")
            pk = [{"seq": 5, "tick": 1, "kind": "action_receipt", "data": {"ok": True, "summary": "x"}},
                  {"seq": 6, "tick": 1, "kind": "telemetry_pulse", "data": {"tick": 1, "cash": 1.0, "assemblies": [{"assembly_id": "a"}]}},
                  {"seq": 7, "tick": 2, "kind": "recon_geoscan", "data": {"body_id": "moon", "cells": [{"lat_deg": 1, "lon_deg": 2, "grades": {}}]}}]
            self.assertEqual(s.ingest(6, pk), 3)
            self.assertEqual(s.ingest(6, pk), 0)  # duplicate replay
            self.assertEqual(s.cursor(), (6, 7))
            c = s.counts()
            self.assertEqual((c["packets"], c["action_receipts"], c["telemetry_pulses"], c["geoscan_cells"]), (3, 1, 1, 1))
            s.ingest(7, [{"seq": 1, "tick": 3, "kind": "event", "data": {}}])  # new epoch, seq restarts
            self.assertEqual(s.cursor(), (7, 1))


class TestDaemonPlanning(unittest.TestCase):
    def test_propellant_split(self):
        need = propellant_requirements(BP, margin=1.0)
        self.assertAlmostEqual(need["lox"], 410 * 0.78 + 110 * 0.857, places=1)
        self.assertAlmostEqual(need["lch4"], 410 * 0.22, places=1)
        self.assertAlmostEqual(need["lh2"], 110 * 0.143, places=1)

    def test_first_orbit_sequence(self):
        snap = {"tick": 440, "company_id": "co-x", "flight_software": {}, "inventories": {},
                "blueprints": {"bp_starter_lifter_mk1": BP},
                "assemblies": {"asm_starter_lifter_1": {"blueprint_id": "bp_starter_lifter_mk1", "node_id": "earth_vandenberg",
                                                        "in_transit": False, "flight_programs": {}}}}
        m = FirstOrbitMission()
        plan = m.plan(snap, {"home_weather": {"clearance": "clear"}}, CAT)
        kinds = [a["kind"] for _, _, acts in plan for a in acts]
        self.assertIn("upload_flight_software", kinds)
        self.assertIn("spot_trade", kinds)
        self.assertNotIn("launch_transit", kinds)
        # everything satisfied -> launch only when clear
        need = propellant_requirements(BP)
        asm = snap["assemblies"]["asm_starter_lifter_1"]
        for k, v in need.items():
            asm[f"fuel_{k}_t"] = v
        from groundseg.daemon.control import source_hash
        progs = {}
        for ph, fn in m.programs.items():
            name = f"{ph}-{source_hash((SW / fn).read_text())}"
            progs[f"gnc-{ph}"] = {"name": name}
            asm["flight_programs"][ph] = f"gnc-{ph}"
        snap["flight_software"] = progs
        self.assertEqual(m.plan(snap, {"home_weather": {"clearance": "scrub"}}, CAT), [])
        plan = m.plan(snap, {"home_weather": {"clearance": "clear"}}, CAT)
        self.assertEqual(plan[0][2][0]["kind"], "launch_transit")
        self.assertIn("launch_azimuth_deg", plan[0][2][0])


if __name__ == "__main__":
    unittest.main()
