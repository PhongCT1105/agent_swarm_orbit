"""Monte Carlo dispersion sweeps over the local RK4 twin ($0 per run)."""
from __future__ import annotations

from collections import Counter
from typing import Iterable, Optional

from .rk4 import FlightSim, SimConfig, Vehicle
from .vm import load_program


def sweep_ascent(blueprint: dict, spaceport: dict, azimuth_deg: float, ascent_src: str,
                 booster_src: Optional[str] = None, seeds: Iterable[int] = range(50),
                 winds: Iterable[float] = (0.0,), target_alt_m: float = 220_000.0, payload_t: float = 0.0) -> dict:
    veh = Vehicle.from_blueprint(blueprint)
    rows = []
    for w in winds:
        for seed in seeds:
            asc = load_program(ascent_src)
            bst = load_program(booster_src) if booster_src else None
            sim = FlightSim(veh, SimConfig(spaceport, azimuth_deg, target_alt_m=target_alt_m, payload_t=payload_t,
                                           live_wind_shear_ms=w, seed=seed, record_every=10 ** 9))
            r = sim.run_ascent(asc, bst)
            rows.append({
                "seed": seed, "wind": w, "outcome": r.outcome, "diag": r.diagnostic,
                "peri_km": r.periapsis_m / 1000, "apo_km": r.apoapsis_m / 1000, "peak_q": r.peak_q_pa,
                "peak_g": r.peak_g, "s2_left_t": r.propellant_remaining_t,
                "booster": r.booster.outcome if r.booster else None,
                "booster_diag": r.booster.diagnostic if r.booster else None,
            })
    ok = [r for r in rows if r["outcome"] == "success"]
    return {
        "runs": len(rows),
        "ascent_success_rate": len(ok) / max(1, len(rows)),
        "booster_outcomes": dict(Counter(r["booster"] for r in rows)),
        "failures": [r for r in rows if r["outcome"] != "success"][:10],
        "booster_failures": [r for r in rows if r["booster"] not in (None, "success")][:10],
        "min_peri_km": min((r["peri_km"] for r in ok), default=None),
        "max_apo_km": max((r["apo_km"] for r in ok), default=None),
        "max_q_pa": max((r["peak_q"] for r in rows), default=None),
        "min_s2_left_t": min((r["s2_left_t"] for r in ok), default=None),
        "rows": rows,
    }
