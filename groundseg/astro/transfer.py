"""Patched-conic transfer planner: chooses departure tick + explicit ``tof_hours``.

Model (mirrors /docs/physics §3):
  * Same central body (e.g. leo_return -> geo_ring): Lambert between the two
    node states; dv = |v1 - v_dep| + |v_arr - v2|.
  * Different central bodies (Earth-bound -> Moon-bound, Earth -> Mars, ...):
    Lambert between the two central bodies in their common frame gives v_inf at
    each end; Oberth burns from/into circular orbits at the node radii:
        dv = sqrt(v_inf^2 + 2 mu / r_p) - sqrt(mu / r_p)
The server evaluates *your* (depart_hours, tof_hours); this module searches the
grid (a porkchop) and returns the cheapest admissible pair.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Iterable, List, Optional

from .kepler import (BODY_RADIUS_KM, MU, SIM_HOURS_PER_TICK, Ephemeris, norm, sub)
from .lambert import lambert

TOF_MIN_H, TOF_MAX_H = 1.0, 200_000.0


@dataclass
class TransferPlan:
    from_node: str
    to_node: str
    depart_tick: int
    tof_hours: float
    arrive_tick: float
    dv_depart_kms: float
    dv_arrive_kms: float
    dv_total_kms: float
    frame: str
    v_inf_depart_kms: float = 0.0
    v_inf_arrive_kms: float = 0.0

    def as_dict(self) -> dict:
        return asdict(self)


def oberth_dv(v_inf: float, mu: float, r_p: float) -> float:
    v_c = math.sqrt(mu / r_p)
    return math.sqrt(v_inf * v_inf + 2.0 * mu / r_p) - v_c


def _parking_radius(eph: Ephemeris, node: str, body: str) -> float:
    """Radius (km) of the node's orbit about ``body`` (surface nodes -> body radius)."""
    if node == body:
        return BODY_RADIUS_KM.get(body, 1000.0) + (220.0 if body == "earth" else 100.0)
    el = eph.elements.get(node)
    n = eph.nodes.get(node, {})
    if el is not None and n.get("kind") == "orbital" and el.parent == body:
        return el.a_km
    if el is not None and n.get("kind") == "surface":
        return BODY_RADIUS_KM.get(body, el.a)
    return BODY_RADIUS_KM.get(body, 1000.0) + 200.0


def _common_frame(a: str, b: str) -> str:
    if a == b:
        return a
    if {a, b} <= {"earth", "moon"}:
        return "earth"
    return "sun"


def evaluate(eph: Ephemeris, from_node: str, to_node: str, depart_tick: float, tof_hours: float) -> Optional[TransferPlan]:
    t0 = depart_tick * SIM_HOURS_PER_TICK
    t1 = t0 + tof_hours
    tof_s = tof_hours * 3600.0
    b0, b1 = eph.central_body(from_node), eph.central_body(to_node)
    if b0 == b1:
        mu = MU[b0]
        r1, v1n = eph.node_state_rel(from_node, t0, b0)
        r2, v2n = eph.node_state_rel(to_node, t1, b0)
        best = None
        for pro in (True, False):
            sol = lambert(r1, r2, tof_s, mu, prograde=pro)
            if sol is None:
                continue
            dv0, dv1 = norm(sub(sol[0], v1n)), norm(sub(v2n, sol[1]))
            if best is None or dv0 + dv1 < best[0] + best[1]:
                best = (dv0, dv1)
        if best is None:
            return None
        return TransferPlan(from_node, to_node, int(depart_tick), tof_hours, depart_tick + tof_hours / SIM_HOURS_PER_TICK,
                            best[0], best[1], best[0] + best[1], b0)
    frame = _common_frame(b0, b1)
    mu = MU[frame]
    # positions of the departure/arrival *bodies* in the common frame
    if frame == b0:  # e.g. earth-bound -> moon: depart from node itself
        r1, v1b = eph.node_state_rel(from_node, t0, frame)
    else:
        r1, v1b = eph.node_state_rel(b0, t0, frame) if b0 in eph.nodes else _body_rel(eph, b0, frame, t0)
    if frame == b1:
        r2, v2b = eph.node_state_rel(to_node, t1, frame)
    else:
        r2, v2b = _body_rel(eph, b1, frame, t1)
    best = None
    for pro in (True, False):
        sol = lambert(r1, r2, tof_s, mu, prograde=pro)
        if sol is None:
            continue
        vinf0, vinf1 = norm(sub(sol[0], v1b)), norm(sub(sol[1], v2b))
        dv0 = vinf0 if frame == b0 else oberth_dv(vinf0, MU[b0], _parking_radius(eph, from_node, b0))
        dv1 = vinf1 if frame == b1 else oberth_dv(vinf1, MU[b1], _parking_radius(eph, to_node, b1))
        if best is None or dv0 + dv1 < best[0] + best[1]:
            best = (dv0, dv1, vinf0, vinf1)
    if best is None:
        return None
    return TransferPlan(from_node, to_node, int(depart_tick), tof_hours, depart_tick + tof_hours / SIM_HOURS_PER_TICK,
                        best[0], best[1], best[0] + best[1], frame, best[2], best[3])


def _body_rel(eph: Ephemeris, body: str, frame: str, t: float):
    bp, bv = eph.body_state(body, t)
    fp, fv = eph.body_state(frame, t)
    return sub(bp, fp), sub(bv, fv)


def default_tof_grid(eph: Ephemeris, from_node: str, to_node: str) -> List[float]:
    """Reasonable TOF search range (hours) from the Hohmann time of the dominant leg."""
    b0, b1 = eph.central_body(from_node), eph.central_body(to_node)
    frame = _common_frame(b0, b1)
    mu = MU[frame]
    try:
        if frame == b0 == b1:
            ra = norm(eph.node_state_rel(from_node, 0.0, frame)[0])
            rb = norm(eph.node_state_rel(to_node, 0.0, frame)[0])
        else:
            ra = norm((eph.node_state_rel(from_node, 0.0, frame) if frame == b0 else _body_rel(eph, b0, frame, 0.0))[0])
            rb = norm((eph.node_state_rel(to_node, 0.0, frame) if frame == b1 else _body_rel(eph, b1, frame, 0.0))[0])
    except KeyError:
        ra = rb = 7000.0
    t_h = math.pi * math.sqrt(((ra + rb) / 2.0) ** 3 / mu) / 3600.0
    lo, hi = max(TOF_MIN_H, 0.35 * t_h), min(TOF_MAX_H, 2.2 * t_h)
    n = 48
    return [lo * (hi / lo) ** (k / (n - 1)) for k in range(n)]


def porkchop(eph: Ephemeris, from_node: str, to_node: str, start_tick: int, window_ticks: int = 60,
             tick_step: int = 1, tofs: Optional[Iterable[float]] = None, max_dv_kms: Optional[float] = None,
             max_tof_hours: Optional[float] = None) -> Optional[TransferPlan]:
    """Cheapest (depart_tick, tof_hours) over a departure window."""
    tofs = list(tofs) if tofs is not None else default_tof_grid(eph, from_node, to_node)
    if max_tof_hours:
        tofs = [t for t in tofs if t <= max_tof_hours] or [max_tof_hours]
    best: Optional[TransferPlan] = None
    for dt in range(0, window_ticks + 1, tick_step):
        for tof in tofs:
            p = evaluate(eph, from_node, to_node, start_tick + dt, tof)
            if p is None or (max_dv_kms and p.dv_total_kms > max_dv_kms):
                continue
            if best is None or p.dv_total_kms < best.dv_total_kms:
                best = p
    if best is None:
        return None
    # local refinement on tof (golden-section)
    lo, hi = best.tof_hours * 0.85, best.tof_hours * 1.15
    g = (math.sqrt(5) - 1) / 2
    for _ in range(40):
        a, b = hi - g * (hi - lo), lo + g * (hi - lo)
        pa = evaluate(eph, from_node, to_node, best.depart_tick, a)
        pb = evaluate(eph, from_node, to_node, best.depart_tick, b)
        fa = pa.dv_total_kms if pa else 1e9
        fb = pb.dv_total_kms if pb else 1e9
        if fa < fb:
            hi = b
        else:
            lo = a
    p = evaluate(eph, from_node, to_node, best.depart_tick, round((lo + hi) / 2, 3))
    if p and p.dv_total_kms <= best.dv_total_kms:
        best = p
    best.tof_hours = round(max(TOF_MIN_H, min(TOF_MAX_H, best.tof_hours)), 3)
    return best
