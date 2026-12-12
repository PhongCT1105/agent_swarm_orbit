"""Earth surface launch geometry (/docs/physics §2).

    v_rot = 465.1 * cos(lat) * sin(az)            (m/s)
    cos(inc_achieved) = cos(lat) * sin(az)
    dv_plane = 2 * v_orb * sin(|inc_achieved - inc_target| / 2)

The server requires an explicit ``launch_azimuth_deg`` within the spaceport's
[min_azimuth_deg, max_azimuth_deg] corridor.  ``solve_azimuth`` searches the
corridor for the azimuth minimising the plane-change penalty (ties broken by the
larger rotational assist), returning a full breakdown.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict
from typing import Optional

MU_EARTH_M = 3.986004418e14
R_EARTH_M = 6_371_000.0

# /docs/physics Earth orbital shells
EARTH_SHELLS = {
    "leo_equatorial": (400.0, 2.5),
    "leo_return": (400.0, 51.64),
    "leo_freeflyer": (560.0, 28.5),
    "sso_polar": (620.0, 97.6),
    "meo_ring": (20_200.0, 55.0),
    "geo_ring": (35_786.0, 0.2),
}


def achieved_inclination(lat_deg: float, az_deg: float) -> float:
    c = math.cos(math.radians(lat_deg)) * math.sin(math.radians(az_deg))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def rotational_assist(lat_deg: float, az_deg: float) -> float:
    return 465.1 * math.cos(math.radians(lat_deg)) * math.sin(math.radians(az_deg))


def v_circ(alt_km: float) -> float:
    return math.sqrt(MU_EARTH_M / (R_EARTH_M + alt_km * 1000.0))


def plane_change_dv(v_orb: float, inc_a: float, inc_t: float) -> float:
    return 2.0 * v_orb * math.sin(math.radians(abs(inc_a - inc_t)) / 2.0)


@dataclass
class AzimuthSolution:
    spaceport_id: str
    target_node: str
    launch_azimuth_deg: float
    achieved_inc_deg: float
    target_inc_deg: float
    plane_change_dv_ms: float
    rotational_assist_ms: float
    feasible_direct: bool  # achieved inclination == target within 0.05 deg

    def as_dict(self) -> dict:
        return asdict(self)


def _candidates(lat: float, inc_t: float, lo: float, hi: float):
    """Exact azimuths that hit inc_t (both branches) clipped to the corridor, plus a fine grid."""
    c = math.cos(math.radians(inc_t)) / max(1e-12, math.cos(math.radians(lat)))
    out = []
    if -1.0 <= c <= 1.0:
        a = math.degrees(math.asin(c))
        for az in (a, 180.0 - a, a + 360.0, 180.0 - a + 360.0, a - 360.0):
            out.append(az)
    n = 721
    for k in range(n):
        out.append(lo + (hi - lo) * k / (n - 1))
    return [az for az in out if lo - 1e-9 <= az <= hi + 1e-9]


def solve_azimuth(spaceport: dict, target_node: str, target_inc_deg: Optional[float] = None,
                  alt_km: Optional[float] = None, margin_deg: float = 0.05) -> AzimuthSolution:
    lat = float(spaceport["lat_deg"])
    lo, hi = float(spaceport["min_azimuth_deg"]), float(spaceport["max_azimuth_deg"])
    lo_m, hi_m = lo + margin_deg, hi - margin_deg  # stay strictly inside the corridor
    alt, inc_t = EARTH_SHELLS.get(target_node, (alt_km or 400.0, target_inc_deg or 51.64))
    if target_inc_deg is not None:
        inc_t = target_inc_deg
    if alt_km is not None:
        alt = alt_km
    v = v_circ(alt)
    best = None
    for az in _candidates(lat, inc_t, lo_m, hi_m):
        inc_a = achieved_inclination(lat, az)
        dv = plane_change_dv(v, inc_a, inc_t)
        key = (round(dv, 6), -rotational_assist(lat, az))
        if best is None or key < best[0]:
            best = (key, az, inc_a, dv)
    _, az, inc_a, dv = best
    return AzimuthSolution(spaceport["id"], target_node, round(az, 4), inc_a, inc_t, dv,
                           rotational_assist(lat, az), abs(inc_a - inc_t) < 0.05)
