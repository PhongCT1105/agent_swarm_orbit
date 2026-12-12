"""Adaptive forecaster: online models, ensemble re-weighting, intervals, change detection, persistence,
forecast log + backfill, tools.  Synthetic rows in a temp Store; never the network, never the live DB."""
from __future__ import annotations

import json
import math
import random
import tempfile
import time
import unittest
from pathlib import Path

from groundseg.db import Store
from groundseg.agent.forecast import (ArRlsModel, DriftModel, EwmaModel, Forecaster, HoltModel, NaiveModel,
                                      PageHinkley, SeriesModel, forecast_tools)
from groundseg.agent.tools import ToolSpec

EPOCH = 1
US = "co-1"


def feed(sm: SeriesModel, pts):
    shifts = []
    for t, y in pts:
        s, _ = sm.observe(t, y)
        if s:
            shifts.append(s)
    return shifts


def family_weight(sm: SeriesModel, h: int, prefixes) -> float:
    w = sm.weights(h)
    return sum(wi for m, wi in zip(sm.models, w) if m.family.startswith(tuple(prefixes)))


class FakeState:
    def __init__(self, tick=None):
        self._tick = tick

    def tick(self):
        return self._tick


# ============================================================== single models
class TestModels(unittest.TestCase):
    def run_model(self, m, pts):
        prev = None
        for t, y in pts:
            m.update(t, y, 0.0 if prev is None else float(t - prev))
            prev = t
        return m

    def test_constant_all_models(self):
        pts = [(t, 42.0) for t in range(0, 300, 3)]
        for m in (NaiveModel(), DriftModel(), EwmaModel({"alpha": 0.1}), HoltModel(), ArRlsModel({"p": 1}),
                  ArRlsModel({"p": 3, "lam": 0.995})):
            self.run_model(m, pts)
            self.assertAlmostEqual(m.predict(50, 3.0), 42.0, places=4, msg=m.label())

    def test_linear_trend_holt_and_drift(self):
        # irregular spacing: the models step on tick deltas
        rng = random.Random(1)
        t, pts = 0, []
        while t < 600:
            pts.append((t, 5.0 + 2.0 * t))
            t += rng.choice((1, 2, 3, 5))
        last_t, last_y = pts[-1]
        for m in (DriftModel(), HoltModel({"alpha": 0.2, "beta": 0.05})):
            self.run_model(m, pts)
            self.assertAlmostEqual(m.predict(50), last_y + 100.0, delta=1.0, msg=m.label())
        holt = self.run_model(HoltModel({"alpha": 0.2, "beta": 0.05}), pts)
        self.assertAlmostEqual(holt.s["b"], 2.0, delta=0.02)
        # EWMA lags a trend, naive stays flat
        ew = self.run_model(EwmaModel({"alpha": 0.1}), pts)
        self.assertLess(ew.predict(50), last_y)
        self.assertEqual(self.run_model(NaiveModel(), pts).predict(50), last_y)

    def test_damped_holt_flattens(self):
        pts = [(t, float(t)) for t in range(300)]
        m = self.run_model(HoltModel({"alpha": 0.3, "beta": 0.1, "phi": 0.9}), pts)
        self.assertLess(m.predict(1000) - pts[-1][1], 20.0)
        self.assertGreater(m.predict(1000), pts[-1][1])

    def test_ar1_recovers_coefficient_and_mean(self):
        rng = random.Random(7)
        y, pts = 10.0, []
        for t in range(1500):
            y = 3.0 + 0.7 * y + rng.gauss(0, 0.5)
            pts.append((t, y))
        m = self.run_model(ArRlsModel({"p": 1, "lam": 0.999}), pts)
        co = m.coefficients()
        self.assertAlmostEqual(co["phi"][0], 0.7, delta=0.08)
        self.assertAlmostEqual(co["intercept"], 3.0, delta=0.8)
        self.assertAlmostEqual(m.predict(200, 1.0), 10.0, delta=0.7)        # long-run mean 3/(1-0.7)
        one = m.predict(1, 1.0)
        self.assertAlmostEqual(one, 3.0 + 0.7 * pts[-1][1], delta=0.3)

    def test_ewma_irregular_dt_equivalence(self):
        a, b = EwmaModel({"alpha": 0.1}), EwmaModel({"alpha": 0.1})
        a.update(0, 0.0, 0.0)
        a.update(4, 10.0, 4.0)
        b.update(0, 0.0, 0.0)
        for t in (1, 2, 3, 4):      # same value seen every tick vs once after 4 ticks
            b.update(t, 10.0, 1.0)
        self.assertAlmostEqual(a.predict(1), b.predict(1), places=9)


# ============================================================== series engine
class TestSeriesEngine(unittest.TestCase):
    def test_weights_shift_after_regime_change(self):
        rng = random.Random(3)
        sm = SeriesModel("x", horizons=(10, 50))
        feed(sm, [(t, 100.0 + rng.gauss(0, 1.0)) for t in range(0, 400)])
        flat_before = family_weight(sm, 10, ("ewma", "naive", "ar"))
        trend_before = family_weight(sm, 10, ("holt", "drift"))
        self.assertGreater(family_weight(sm, 10, ("ewma",)), sm.weights(10)[0])       # smoothing beats last value
        shifts = feed(sm, [(t, 100.0 + 2.0 * (t - 400) + rng.gauss(0, 1.0)) for t in range(400, 800)])
        trend_after = family_weight(sm, 10, ("holt", "drift", "ar"))
        self.assertGreater(trend_after, 0.7)
        self.assertLess(family_weight(sm, 10, ("ewma", "naive")), 0.3)
        self.assertGreater(trend_after, trend_before)
        self.assertGreater(flat_before, 0.3)
        self.assertTrue(any(400 <= s["tick"] <= 460 for s in shifts), shifts)
        fc = sm.forecast(50)
        self.assertAlmostEqual(fc["p50"], fc["last"] + 100.0, delta=20.0)
        self.assertGreater(fc["trend_per_tick"], 1.5)
        self.assertTrue(fc["best_model"].startswith(("holt", "drift", "ar")), fc["best_model"])

    def test_intervals_cover_about_80pct(self):
        rng = random.Random(11)
        sm = SeriesModel("x", horizons=(10, 50))
        t = 0
        while t < 3000:
            sm.observe(t, 50.0 + 0.05 * t + rng.gauss(0, 2.0))
            t += rng.choice((1, 2, 3, 4))
        for h in (10, 50):
            n, _, _, covered = sm.online[h]
            self.assertGreater(n, 100)
            self.assertTrue(0.68 <= covered / n <= 0.93, (h, covered / n))
        fc = sm.forecast(10)
        self.assertLess(fc["p10"], fc["p50"])
        self.assertLess(fc["p50"], fc["p90"])

    def test_page_hinkley_detects_level_shift(self):
        rng = random.Random(5)
        ph = PageHinkley()
        alarms = [(i, ph.step(rng.gauss(0, 1))) for i in range(1000)]
        self.assertEqual([a for a in alarms if a[1]], [])
        hits = [i for i in range(1000, 1050) if ph.step(rng.gauss(4, 1))]
        self.assertTrue(hits and hits[0] < 1010, hits)
        # in the series engine: a 10-sigma level shift is flagged within a few points, never before it
        sm = SeriesModel("lvl", horizons=(10,))
        before = feed(sm, [(t, 20.0 + rng.gauss(0, 1.0)) for t in range(0, 600, 2)])
        self.assertEqual(before, [])
        after = feed(sm, [(t, 30.0 + rng.gauss(0, 1.0)) for t in range(600, 700, 2)])
        self.assertTrue(after, "shift not detected")
        self.assertLessEqual(after[0]["tick"], 620)
        self.assertEqual(after[0]["direction"], "up")
        self.assertEqual(sm.forecast(10)["regime_shift_tick"], after[0]["tick"])

    def test_regrid_extends_alpha_grid_on_random_walk(self):
        rng = random.Random(9)
        sm = SeriesModel("rw", horizons=(10, 50))
        before = max(m.p["alpha"] for m in sm.models if m.family == "ewma")
        y, pts = 0.0, []
        for t in range(1200):
            y += rng.gauss(0, 1.0)
            pts.append((t, y))
        feed(sm, pts)
        after = max(m.p["alpha"] for m in sm.models if m.family == "ewma")
        self.assertGreater(sm.regrids, 0)
        self.assertGreater(after, before)
        self.assertEqual(len({m.label() for m in sm.models}), len(sm.models))

    def test_bounds_and_monotone(self):
        sm = SeriesModel("asset:a:health", lo=0.0, hi=1.0)
        feed(sm, [(t, max(0.06, 0.9 - 0.02 * t)) for t in range(40)])
        fc = sm.forecast(1000)
        self.assertGreaterEqual(fc["p10"], 0.0)
        self.assertLessEqual(fc["p90"], 1.0)
        rev = SeriesModel("us:beamed_revenue", lo=0.0, monotone=True)
        feed(rev, [(t, 100.0 * t) for t in range(50)] + [(t, 4900.0) for t in range(50, 80)])
        fc = rev.forecast(200)
        self.assertGreaterEqual(fc["p10"], fc["last"])

    def test_state_roundtrip(self):
        rng = random.Random(2)
        sm = SeriesModel("x")
        feed(sm, [(t, 10.0 + 0.1 * t + rng.gauss(0, 0.3)) for t in range(0, 500, 2)])
        sm2 = SeriesModel.from_dict(json.loads(json.dumps(sm.to_dict())))
        self.assertEqual(sm.forecast(50), sm2.forecast(50))
        for t in range(500, 520, 2):
            y = 10.0 + 0.1 * t
            sm.observe(t, y)
            sm2.observe(t, y)
        self.assertEqual(sm.forecast(200), sm2.forecast(200))

    def test_garbage_points_ignored(self):
        sm = SeriesModel("x")
        for t, y in ((0, 1.0), (0, 2.0), (1, float("nan")), (2, None), (3, "abc"), (4, 2.0), (3, 9.0)):
            sm.observe(t, y)
        self.assertEqual((sm.n, sm.t, sm.y), (2, 4, 2.0))


# ============================================================== DB-backed forecaster
class ForecastDbBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "gs.sqlite3"
        self.store = Store(self.path)
        self.store.set_meta("hello", {"company_id": US})
        self.seq = 0

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def pulse(self, tick, cash=1e6, beamed=0.0, compute=0.0, assemblies=()):
        self.seq += 1
        pkt = {"seq": self.seq, "tick": tick, "kind": "telemetry_pulse",
               "data": {"tick": tick, "cash": cash, "beamed_power_revenue_usd": beamed,
                        "orbital_compute_revenue_usd": compute, "credit_debt": 0.0,
                        "home_weather": {"clearance": "clear"},
                        "assemblies": [{"assembly_id": a, "health": h, "bus_temp_k": k, "node_id": "leo_freeflyer",
                                        "label": a, "in_transit": False} for a, h, k in assemblies]}}
        self.store.ingest(EPOCH, [pkt])

    def macro(self, tick, sectors: dict):
        full = {sid: {"sector_id": sid, "base_price_usd": 100.0, "clearing_price_usd": p, "saturation_ratio": s}
                for sid, (p, s) in sectors.items()}
        self.store.snapshot("market_snapshots", tick, "macro", {"tick": tick, "sectors": full,
                                                                  "macro_economy": {"sectors": full}})

    def leaderboard(self, tick, rows):
        lb = [{"rank": i + 1, "score": {"company_id": c, "name": c, "net_economic_value": n}}
              for i, (c, n) in enumerate(rows)]
        self.store.snapshot("market_snapshots", tick, "leaderboard", {"tick": tick, "leaderboard": lb})

    def trending_macro(self, t_from, t_to, step=4, seed=0):
        rng = random.Random(seed)
        for t in range(t_from, t_to, step):
            self.macro(t, {"orbital_compute": (200.0 + 0.5 * t + rng.gauss(0, 1.0), 0.5 + 0.001 * t),
                           "rare_metals": (105000.0, 0.0)})


class TestForecasterDb(ForecastDbBase):
    def test_empty_db(self):
        f = Forecaster(self.store)
        out = f.update()
        self.assertEqual(out["series_updated"], 0)
        self.assertEqual(out["regime_shifts"], [])
        self.assertEqual(f.series_names(), [])
        self.assertIsNone(f.forecast("macro:x:price", 50))
        self.assertEqual(f.outlook(), [])
        acc = f.accuracy()
        self.assertEqual(acc["realized"], {})
        self.assertEqual(f.update(tick=5)["series_updated"], 0)

    def test_extracts_all_series_kinds(self):
        for t in range(100, 160, 2):
            self.pulse(t, cash=1e6 - 100 * t, beamed=10.0 * t, assemblies=[("asm-1", 0.9 - 0.001 * t, 290.0)])
        self.pulse(158, cash=1.0)       # duplicate tick: the newest row wins
        for t in range(100, 160, 5):
            self.macro(t, {"beamed_energy": (450.0, 0.1)})
            self.leaderboard(t, [(US, 5e6 + t), ("co-2", 4e6 - t)])
        self.store.snapshot("state_snapshots", 120, "catalog", {"tick": 120, "spot_prices_earth": {"lox": 140.4}})
        f = Forecaster(self.store, FakeState(160))
        out = f.update()
        names = set(f.series_names())
        for n in ("us:cash", "us:beamed_revenue", "us:compute_revenue", "us:nev", "rival:co-2:nev",
                  "macro:beamed_energy:price", "macro:beamed_energy:saturation", "asset:asm-1:health",
                  "asset:asm-1:temp", "earth:lox:price"):
            self.assertIn(n, names)
        self.assertNotIn(f"rival:{US}:nev", names)
        self.assertEqual(out["series_updated"], len(names))
        fc = f.forecast("us:cash", 10)
        self.assertEqual(fc["last_tick"], 158)
        self.assertEqual(fc["last"], 1.0)
        for k in ("series", "horizon", "p10", "p50", "p90", "last", "last_tick", "trend_per_tick", "best_model",
                  "weights", "skill"):
            self.assertIn(k, fc)
        # incremental: nothing new -> nothing processed
        self.assertEqual(f.update()["series_updated"], 0)
        self.pulse(160, cash=2.0)
        out = f.update()
        self.assertGreaterEqual(out["series_updated"], 1)
        self.assertEqual(f.forecast("us:cash", 10)["last_tick"], 160)

    def test_skill_positive_on_trend_and_accuracy(self):
        self.trending_macro(0, 1600)
        f = Forecaster(self.store)
        f.update()
        fc = f.forecast("macro:orbital_compute:price", 50)
        self.assertIsNotNone(fc["skill"])
        self.assertGreater(fc["skill"], 0.3)
        self.assertGreater(fc["trend_per_tick"], 0.3)
        acc = f.accuracy()
        real = acc["realized"]["macro:orbital_compute:price"]
        self.assertGreater(real["10"]["n"], 20)
        for h in ("10", "50", "200"):
            self.assertGreater(real[h]["skill"], 0.0, (h, real[h]))
            self.assertGreater(acc["online"]["macro:orbital_compute:price"][h]["skill"], 0.0)
        self.assertTrue(0.5 <= real["10"]["coverage_p10_p90"] <= 1.0, real["10"])
        self.assertIn("10", acc["summary"]["realized"])

    def test_forecasts_logged_and_backfilled(self):
        self.trending_macro(0, 400)
        f = Forecaster(self.store)
        f.update()
        fc = f.forecast("macro:orbital_compute:price", 30)
        row = self.store.conn.execute("SELECT * FROM agent_forecasts WHERE series=? AND horizon=30",
                                      ("macro:orbital_compute:price",)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["made_tick"], fc["last_tick"])
        self.assertIsNone(row["actual"])
        self.assertAlmostEqual(row["p50"], fc["p50"], delta=1e-3 * abs(fc["p50"]))
        n_rows = self.store.conn.execute("SELECT COUNT(*) FROM agent_forecasts").fetchone()[0]
        f.forecast("macro:orbital_compute:price", 30)      # same origin: deduplicated
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM agent_forecasts").fetchone()[0], n_rows)
        self.trending_macro(400, 460, seed=1)
        f.update()
        row = self.store.conn.execute("SELECT * FROM agent_forecasts WHERE series=? AND horizon=30",
                                      ("macro:orbital_compute:price",)).fetchone()
        self.assertIsNotNone(row["actual"])
        self.assertAlmostEqual(row["actual"], 200.0 + 0.5 * row["target_tick"], delta=6.0)
        # every matured logged row got its actual (interpolated between the surrounding observations)
        open_matured = self.store.conn.execute(
            "SELECT COUNT(*) FROM agent_forecasts WHERE series=? AND actual IS NULL AND target_tick <= 456",
            ("macro:orbital_compute:price",)).fetchone()[0]
        self.assertEqual(open_matured, 0)

    def test_persistence_across_instances(self):
        self.trending_macro(0, 800)
        f1 = Forecaster(self.store)
        f1.update()
        a = f1.forecast("macro:orbital_compute:price", 50)
        f2 = Forecaster(self.store)
        b = f2.forecast("macro:orbital_compute:price", 50)
        self.assertEqual(a["weights"], b["weights"])
        self.assertEqual(a["p50"], b["p50"])
        self.assertEqual(a["skill"], b["skill"])
        n_before = b["n_obs"]
        self.assertEqual(f2.update()["series_updated"], 0)        # cursors persisted: no re-ingestion
        self.trending_macro(800, 840, seed=4)
        f2.update()
        c = f2.forecast("macro:orbital_compute:price", 50)
        self.assertEqual(c["n_obs"], n_before + 10)
        # and a third instance on a reopened store still continues
        self.store.close()
        self.store = Store(self.path)
        f3 = Forecaster(self.store)
        self.assertEqual(f3.forecast("macro:orbital_compute:price", 50)["n_obs"], n_before + 10)

    def test_rowid_renumbering_does_not_stall_ingestion(self):
        for t in range(100, 130):
            self.pulse(t, cash=1e6 + t)
        f = Forecaster(self.store)
        f.update()
        self.store.conn.execute("DELETE FROM telemetry_pulses")     # next rowid restarts below the cursor
        self.pulse(140, cash=5.0)
        f.update()
        fc = f.forecast("us:cash", 10)
        self.assertEqual((fc["last_tick"], fc["last"]), (140, 5.0))

    def test_corrupt_state_starts_fresh(self):
        self.trending_macro(0, 100)
        Forecaster(self.store).update()
        self.store.conn.execute("UPDATE agent_forecast_state SET state='{not json' WHERE series=?",
                                ("macro:orbital_compute:price",))
        f = Forecaster(self.store)
        self.assertIsNone(f.forecast("macro:orbital_compute:price", 10))
        self.assertIsNotNone(f.forecast("macro:rare_metals:price", 10))
        f.update()   # must not raise

    def test_outlook_and_regime_report(self):
        rng = random.Random(1)
        for t in range(0, 600, 3):
            lvl = 300.0 if t < 450 else 250.0
            self.macro(t, {"orbital_compute": (lvl + rng.gauss(0, 0.5), 1.0), "rare_metals": (105000.0, 0.0)})
        for t in range(500, 600):
            self.pulse(t, cash=1e6 + t, beamed=5.0 * t, assemblies=[("asm-1", 0.8, 300.5)])
        f = Forecaster(self.store, FakeState(600))
        out = f.update()
        self.assertTrue(any(s["series"] == "macro:orbital_compute:price" and s["direction"] == "down"
                            for s in out["regime_shifts"]), out["regime_shifts"])
        rows = f.outlook()
        names = [r["series"] for r in rows]
        self.assertLessEqual(len(rows), 20)
        self.assertEqual(names[0], "us:cash")
        self.assertIn("macro:orbital_compute:price", names)
        self.assertIn("asset:asm-1:health", names)
        self.assertNotIn("us:compute_revenue", names)          # flat zero is noise
        row = rows[names.index("macro:orbital_compute:price")]
        self.assertEqual(set(row["f"]), {"50", "200", "1000"})
        self.assertIn("regime_shift", row)
        self.assertEqual(len(f.outlook(horizons=(10,), limit=2)), 2)

    def test_update_speed_incremental(self):
        self.trending_macro(0, 2000, step=2)
        for t in range(0, 2000):
            self.pulse(t, cash=1e6 + t, beamed=float(t), assemblies=[("asm-1", 0.9, 290.0)])
        f = Forecaster(self.store)
        f.update()
        self.pulse(2000, cash=1.0, beamed=2000.0, assemblies=[("asm-1", 0.9, 290.0)])
        self.macro(2000, {"orbital_compute": (1200.0, 2.5)})
        t0 = time.perf_counter()
        out = f.update()
        dt = time.perf_counter() - t0
        self.assertGreaterEqual(out["series_updated"], 5)
        self.assertLess(dt, 0.2)


class TestForecastTools(ForecastDbBase):
    def tools(self, f):
        tools = {t.name: t for t in forecast_tools(f)}
        self.assertEqual(set(tools), {"get_forecast", "forecast_accuracy"})
        for t in tools.values():
            self.assertIsInstance(t, ToolSpec)
            self.assertEqual(t.input_schema["type"], "object")
            self.assertFalse(t.input_schema["additionalProperties"])
        return tools

    def test_tools_on_empty_db_and_bad_input(self):
        tools = self.tools(Forecaster(self.store))
        for args in (None, {}, {"series": "us:cash"}, {"series": "nope", "horizon": 10}, {"horizon": "abc"},
                     {"horizon": -5}, "garbage", [1, 2], {"series": 12}):
            for t in tools.values():
                out = t.handler(args)
                json.dumps(out)
        self.assertIn("error", tools["get_forecast"].handler({"series": "nope"}))
        self.assertIn("error", tools["get_forecast"].handler({"horizon": "abc"}))
        self.assertIn("outlook", tools["get_forecast"].handler({}))

    def test_tools_with_data(self):
        self.trending_macro(0, 600)
        for t in range(500, 600):
            self.pulse(t, cash=1e6 - 10.0 * t)
        tools = self.tools(Forecaster(self.store))
        out = tools["get_forecast"].handler({"series": "macro:orbital_compute:price", "horizon": 100})
        self.assertEqual(out["horizon"], 100)
        self.assertLessEqual(out["p10"], out["p50"])
        self.assertLessEqual(out["p50"], out["p90"])
        multi = tools["get_forecast"].handler({"series": "orbital_compute"})
        self.assertEqual(multi["matched"], 2)
        ol = tools["get_forecast"].handler({})
        self.assertTrue(ol["outlook"])
        self.assertEqual(tools["get_forecast"].handler({"horizon": 30})["horizons"], [30])
        acc = tools["forecast_accuracy"].handler({"series_prefix": "macro:"})
        self.assertTrue(acc["realized"])
        self.assertTrue(all(k.startswith("macro:") for k in acc["realized"]))

    def test_tool_survives_broken_forecaster(self):
        f = Forecaster(self.store)
        f.update = lambda tick=None: (_ for _ in ()).throw(RuntimeError("boom"))
        tools = self.tools(f)
        out = tools["get_forecast"].handler({})
        self.assertEqual(out.get("update_error"), "RuntimeError: boom")
        f.accuracy = lambda: 1 / 0
        self.assertIn("error", tools["forecast_accuracy"].handler({}))


if __name__ == "__main__":
    unittest.main()
