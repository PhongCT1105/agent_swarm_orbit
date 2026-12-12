"""Single-revolution Lambert solver (universal variables, Bate-Mueller-White).

Robust bisection/Newton hybrid on the universal variable z; handles elliptic and
hyperbolic transfers, prograde or retrograde.  Units: km, s, km^3/s^2.
"""
from __future__ import annotations

import math
from typing import Optional, Tuple

from .kepler import Vec, cross, dot, norm, scale, sub


def _stumpff_c(z: float) -> float:
    if z > 1e-8:
        s = math.sqrt(z)
        return (1.0 - math.cos(s)) / z
    if z < -1e-8:
        s = math.sqrt(-z)
        return (math.cosh(s) - 1.0) / (-z)
    return 0.5 - z / 24.0 + z * z / 720.0


def _stumpff_s(z: float) -> float:
    if z > 1e-8:
        s = math.sqrt(z)
        return (s - math.sin(s)) / (s ** 3)
    if z < -1e-8:
        s = math.sqrt(-z)
        return (math.sinh(s) - s) / (s ** 3)
    return 1.0 / 6.0 - z / 120.0 + z * z / 5040.0


def lambert(r1: Vec, r2: Vec, tof_s: float, mu: float, prograde: bool = True) -> Optional[Tuple[Vec, Vec]]:
    """Return (v1, v2) in km/s, or None if no single-rev solution converges."""
    R1, R2 = norm(r1), norm(r2)
    if tof_s <= 0 or R1 == 0 or R2 == 0:
        return None
    c12 = cross(r1, r2)
    cos_dth = max(-1.0, min(1.0, dot(r1, r2) / (R1 * R2)))
    dth = math.acos(cos_dth)
    # orientation w.r.t. the ecliptic/world "up" axis (world y)
    if prograde:
        if c12[1] < 0:
            dth = 2 * math.pi - dth
    else:
        if c12[1] >= 0:
            dth = 2 * math.pi - dth
    A = math.sin(dth) * math.sqrt(R1 * R2 / (1.0 - math.cos(dth)))
    if abs(A) < 1e-12:
        return None

    def y(z: float) -> float:
        C = _stumpff_c(z)
        return R1 + R2 + A * (z * _stumpff_s(z) - 1.0) / math.sqrt(C)

    def F(z: float) -> float:
        yz = y(z)
        if yz < 0:
            return float("nan")
        C, S = _stumpff_c(z), _stumpff_s(z)
        return (yz / C) ** 1.5 * S + A * math.sqrt(yz) - math.sqrt(mu) * tof_s

    # bracket: lower bound where y(z) >= 0, upper bound below (2*pi)^2
    lo = -4.0 * math.pi ** 2
    while y(lo) < 0 and lo < 4 * math.pi ** 2:
        lo += 0.1
    hi = 4.0 * math.pi ** 2 - 1e-6
    flo = F(lo)
    fhi = F(hi)
    if math.isnan(flo):
        # shrink until valid
        for _ in range(200):
            lo += 0.05
            flo = F(lo)
            if not math.isnan(flo):
                break
    if math.isnan(flo) or math.isnan(fhi) or flo * fhi > 0:
        # extend lower bound (hyperbolic, very short TOF)
        k = 0
        while (math.isnan(flo) or flo > 0) and k < 200:
            lo -= 10.0 * (k + 1)
            flo = F(lo)
            k += 1
        if math.isnan(flo) or flo * fhi > 0:
            return None
    z = 0.5 * (lo + hi)
    for _ in range(200):
        z = 0.5 * (lo + hi)
        fz = F(z)
        if math.isnan(fz):
            lo = z
            continue
        if abs(fz) < 1e-9 * max(1.0, math.sqrt(mu) * tof_s):
            break
        if (fz > 0) == (fhi > 0):
            hi, fhi = z, fz
        else:
            lo, flo = z, fz
    yz = y(z)
    f = 1.0 - yz / R1
    g = A * math.sqrt(yz / mu)
    gdot = 1.0 - yz / R2
    if abs(g) < 1e-12:
        return None
    v1 = scale(sub(r2, scale(r1, f)), 1.0 / g)
    v2 = scale(sub(scale(r2, gdot), r1), 1.0 / g)
    return v1, v2
