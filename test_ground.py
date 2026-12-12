import unittest, math, ast, json
from pathlib import Path
from unittest.mock import patch
from ground.__main__ import Store, backfill, submit
from ground.orbits import bearings, state, lambert
from ground.twin import ascent, thermal, cooling_kw
from ground.flight import step
from ground.site import step_site


class TestGround(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.s.sync(dict(stream_epoch=1, latest_seq=3, min_available_seq=1))

    def packet(self, n):
        return dict(seq=n, tick=3, kind="flight_playback", data={})

    def test_replay(self):
        for _ in range(2):
            self.s.save(self.packet(1))
        with self.assertRaises(ValueError):
            self.s.save(self.packet(3))
        self.assertEqual(self.s.cursor(), (1, 1))
        self.s.sync(dict(stream_epoch=2, latest_seq=1))
        self.s.save(self.packet(1))
        self.assertEqual(
            self.s.db.execute("select count(*) from packets").fetchone()[0], 2
        )

    @patch("ground.__main__.api")
    def test_lag(self, api):
        api.side_effect = [
            dict(
                stream_epoch=1,
                latest_seq=3,
                min_available_seq=2,
                packets=[self.packet(i)],
                has_more=i < 3,
            )
            for i in [2, 3]
        ]
        backfill(self.s)
        self.assertEqual(self.s.cursor(), (1, 3))
        self.assertEqual(self.s.db.execute("select * from gaps").fetchone(), (1, 1, 1))

    @patch("ground.__main__.api", return_value={"queued": 1})
    def test_key(self, api):
        for i in range(2):
            submit(
                self.s, "demo", dict(company_id="demo", actions=[dict(kind="example")])
            )
        self.assertEqual(*api.call_args_list)

    def test_geometry(self):
        self.assertEqual(
            bearings(dict(lat_deg=0, min_azimuth_deg=0, max_azimuth_deg=180), 0), [90]
        )
        o = dict(
            a=1,
            parent="earth",
            period_hours=4,
            e=0,
            mean_anomaly_0_deg=0,
            inc_deg=90,
            arg_periapsis_deg=0,
            lon_asc_node_deg=0,
        )
        self.assertAlmostEqual(state(o, 1)[0][2], 1)

    def test_lambert(self):
        v, w = lambert([1, 0, 0], [0, 1, 0], math.pi / 2, 1)
        self.assertLess(math.dist(v, [0, 1, 0]), 1e-6)
        self.assertLess(math.dist(w, [-1, 0, 0]), 1e-6)

    def test_ascent(self):
        for d in (0.985, 1, 1.015):
            for t, c in ascent(
                [(30, 400, 8500, 342, 14), (6, 100, 1250, 378, 70)], 5, density=d
            ):
                self.assertLessEqual(t["dyn_pressure_pa"], 52000)
            self.assertEqual(c["throttle"], 0)
            self.assertGreater(t["alt_m"], 145000)

    def test_site(self):
        self.assertLess(thermal(340, 200, 200, 10, 10, 15, 0, 0), 340)
        self.assertGreater(cooling_kw(300, 20.3, 1), cooling_kw(300, 90.2, 1))
        t = dict(
            bus_temp_k=390,
            solar_gen_kw=10,
            nuclear_gen_kw=0,
            base_draw_kw=1,
            fuel_lh2_t=0,
            full_duty_draw_kw=1,
            sel_latched=True,
        )
        self.assertEqual(step_site(t, {})["duty_cycle"], 0)

    def test_other_phases(self):
        for p in ("powered_descent", "booster_landing"):
            cmd = step(
                dict(
                    phase=p,
                    alt_m=30,
                    v_radial_ms=-20,
                    v_rel_tangential_ms=5,
                    max_thrust_kn=20,
                    mass_t=1,
                    local_g_ms2=0.01,
                ),
                {},
            )
            self.assertGreater(cmd["pitch_deg"], 90)
            if p == "powered_descent":
                self.assertTrue(cmd["anchor_grapple"])
        self.assertEqual(
            step(dict(phase="atmospheric_reentry", heat_flux_wm2=500000), {})[
                "aoa_cmd_deg"
            ],
            30,
        )
        self.assertEqual(
            step(
                dict(
                    phase="orbital_docking",
                    rel_x_m=0,
                    rel_y_m=-10,
                    rel_vx_ms=0,
                    rel_vy_ms=0,
                    mean_motion_rad_s=0.001,
                    max_rcs_accel_ms2=0.2,
                ),
                {},
            )["thrust_x"],
            0,
        )

    def test_vm_sources(self):
        for f in ("flight", "site"):
            src = Path("ground", f + ".py").read_bytes()
            self.assertLessEqual(len(src), 24576)
            for node in ast.walk(ast.parse(src)):
                self.assertNotIsInstance(
                    node,
                    (
                        ast.Is,
                        ast.IsNot,
                        ast.Try,
                        ast.With,
                        ast.Lambda,
                        ast.ClassDef,
                        ast.ImportFrom,
                        ast.Tuple,
                        ast.Assert,
                    ),
                )
