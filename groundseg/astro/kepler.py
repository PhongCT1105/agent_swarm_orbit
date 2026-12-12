"""J2000 Keplerian ephemeris for the Space Race catalog (/docs/physics §3).

    M(t) = M0 + 2*pi * t_hours / T_hours,  t_hours = tick * 8.64
    E - e sin E = M ;  x_p = a (cos E - e),  y_p = a sqrt(1-e^2) sin E
    rotated by (inc, RAAN, argp), chained through parent frames.

World frame (verified to 0.0 km against /v1/catalog ``state_vector.pos_km`` for
heliocentric nodes, see tests/test_kepler.py): heliocentric, *y-up*, ecliptic in
the x/z plane.  Standard ecliptic (X, Y, Z) -> world (x, y, z) = (X, Z, -Y).

Implicit parent bodies are not catalog nodes; their models were fit against the
tick-426 catalog:
  * Earth centre: J2000 Earth elements (residual ~130 km).
  * Moon: a=384400 km, e=0.0549, i=5.145, RAAN=125.08, argp=318.15, M0=135.27,
    T=655.728 h (residual < 1 m).  The L-point nodes share these elements.
  * EML1/EML2: Moon vector scaled by a_node/384400; EML4/5: rotated +/-60 deg.
  * SEL1: Earth centre minus 1.5e6 km toward the Sun (~1% residual).
  * Jupiter: standard J2000 elements (~53,000 km residual, fine for planning).
Earth spaceports are omitted on purpose: they rotate with Earth, and LEO launch
planning uses the azimuth solver instead.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

AU_KM = 149_597_870.7
SIM_HOURS_PER_TICK = 8.64
MU = {  # km^3/s^2
    "sun": 1.32712440018e11,
    "earth": 398_600.4418,
    "moon": 4_904.8695,
    "mars": 42_828.37,
    "jupiter": 126_686_534.0,
}
BODY_RADIUS_KM = {"earth": 6371.0, "moon": 1737.4, "mars": 3389.5, "jupiter": 69_911.0, "sun": 696_340.0}

Vec = Tuple[float, float, float]
ZERO: Vec = (0.0, 0.0, 0.0)


def add(a: Vec, b: Vec) -> Vec:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def sub(a: Vec, b: Vec) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def scale(a: Vec, k: float) -> Vec:
    return (a[0] * k, a[1] * k, a[2] * k)


def dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def norm(a: Vec) -> float:
    return math.sqrt(dot(a, a))


def cross(a: Vec, b: Vec) -> Vec:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def rotate_about(v: Vec, axis: Vec, ang_deg: float) -> Vec:
    k = scale(axis, 1.0 / norm(axis))
    th = math.radians(ang_deg)
    c, s = math.cos(th), math.sin(th)
    kv, kd = cross(k, v), dot(k, v)
    return (v[0] * c + kv[0] * s + k[0] * kd * (1 - c),
            v[1] * c + kv[1] * s + k[1] * kd * (1 - c),
            v[2] * c + kv[2] * s + k[2] * kd * (1 - c))


def to_world(v: Vec) -> Vec:
    return (v[0], v[2], -v[1])


def from_world(v: Vec) -> Vec:
    return (v[0], -v[2], v[1])


def tick_to_hours(tick: float) -> float:
    return tick * SIM_HOURS_PER_TICK


def solve_kepler(M: float, e: float, tol: float = 1e-13) -> float:
    M = math.fmod(M, 2.0 * math.pi)
    E = M if e < 0.8 else math.pi
    for _ in range(60):
        dE = -(E - e * math.sin(E) - M) / (1.0 - e * math.cos(E))
        E += dE
        if abs(dE) < tol:
            break
    return E


@dataclass(frozen=True)
class Elements:
    a: float  # AU when parent == "sun", else km
    e: float
    inc_deg: float
    raan_deg: float
    argp_deg: float
    M0_deg: float
    period_hours: float
    parent: str

    @classmethod
    def from_catalog(cls, oe: dict) -> "Elements":
        return cls(float(oe["a"]), float(oe["e"]), float(oe["inc_deg"]), float(oe["lon_asc_node_deg"]),
                   float(oe["arg_periapsis_deg"]), float(oe["mean_anomaly_0_deg"]),
                   float(oe["period_hours"]), str(oe["parent"]))

    @property
    def a_km(self) -> float:
        return self.a * AU_KM if self.parent == "sun" else self.a


def ecliptic_state(el: Elements, t_hours: float) -> Tuple[Vec, Vec]:
    """State relative to parent, standard ecliptic frame: km, km/s."""
    if el.period_hours <= 0:
        return ZERO, ZERO
    a, e = el.a_km, el.e
    n = 2.0 * math.pi / (el.period_hours * 3600.0)
    E = solve_kepler(math.radians(el.M0_deg) + 2.0 * math.pi * t_hours / el.period_hours, e)
    cE, sE = math.cos(E), math.sin(E)
    sq = math.sqrt(max(0.0, 1.0 - e * e))
    xp, yp = a * (cE - e), a * sq * sE
    Edot = n / (1.0 - e * cE)
    vxp, vyp = -a * sE * Edot, a * sq * cE * Edot
    i, O, w = math.radians(el.inc_deg), math.radians(el.raan_deg), math.radians(el.argp_deg)
    cO, sO, ci, si, cw, sw = math.cos(O), math.sin(O), math.cos(i), math.sin(i), math.cos(w), math.sin(w)
    r11, r12 = cO * cw - sO * sw * ci, -cO * sw - sO * cw * ci
    r21, r22 = sO * cw + cO * sw * ci, -sO * sw + cO * cw * ci
    r31, r32 = sw * si, cw * si
    return ((r11 * xp + r12 * yp, r21 * xp + r22 * yp, r31 * xp + r32 * yp),
            (r11 * vxp + r12 * vyp, r21 * vxp + r22 * vyp, r31 * vxp + r32 * vyp))


def world_state(el: Elements, t_hours: float) -> Tuple[Vec, Vec]:
    p, v = ecliptic_state(el, t_hours)
    return to_world(p), to_world(v)


EARTH_HELIO = Elements(1.00000261, 0.01671123, 0.0, -11.26064, 114.20783, -2.48284, 8766.0, "sun")
MOON_GEO = Elements(384_400.0, 0.0549, 5.145, 125.08, 318.15, 135.27, 655.728, "earth")
JUPITER_HELIO = Elements(5.2026, 0.0484, 1.303, 100.464, 273.867, 20.020, 103_982.0, "sun")
MOON_A_KM = 384_400.0
LAGRANGE_SCALE = {"earth_moon_l1": 326_400.0 / MOON_A_KM, "earth_moon_l2": 448_900.0 / MOON_A_KM}
LAGRANGE_ANGLE = {"earth_moon_l4": 60.0, "earth_moon_l5": -60.0}
SEL1_DIST_KM = 1_500_000.0


def earth_state(t: float) -> Tuple[Vec, Vec]:
    return world_state(EARTH_HELIO, t)


def moon_rel_state(t: float) -> Tuple[Vec, Vec]:
    return world_state(MOON_GEO, t)


class Ephemeris:
    """World-frame heliocentric states for every plannable catalog node."""

    def __init__(self, catalog: dict):
        self.nodes: Dict[str, dict] = {n["id"]: n for n in catalog.get("nodes", [])}
        self.elements: Dict[str, Elements] = {
            nid: Elements.from_catalog(n["orbital_elements"])
            for nid, n in self.nodes.items() if n.get("orbital_elements")
        }

    # ----- implicit bodies -------------------------------------------------
    def body_state(self, body: str, t: float) -> Tuple[Vec, Vec]:
        if body == "sun":
            return ZERO, ZERO
        if body == "earth":
            return earth_state(t)
        if body == "moon":
            ep, ev = earth_state(t)
            mp, mv = moon_rel_state(t)
            return add(ep, mp), add(ev, mv)
        if body in LAGRANGE_SCALE:
            k = LAGRANGE_SCALE[body]
            ep, ev = earth_state(t)
            mp, mv = moon_rel_state(t)
            return add(ep, scale(mp, k)), add(ev, scale(mv, k))
        if body in LAGRANGE_ANGLE:
            ep, ev = earth_state(t)
            mp, mv = moon_rel_state(t)
            h = cross(mp, mv)
            ang = LAGRANGE_ANGLE[body]
            return add(ep, rotate_about(mp, h, ang)), add(ev, rotate_about(mv, h, ang))
        if body == "sun_earth_l1":
            ep, ev = earth_state(t)
            return sub(ep, scale(ep, SEL1_DIST_KM / norm(ep))), ev
        if body == "jupiter":
            return world_state(JUPITER_HELIO, t)
        if body in self.elements and self.elements[body].parent == "sun":  # mars, venus, ...
            return world_state(self.elements[body], t)
        raise KeyError(f"no model for body {body!r}")

    # ----- nodes -----------------------------------------------------------
    def central_body(self, node_id: str) -> str:
        """Gravitating body a node is bound to (for transfer planning)."""
        if node_id in ("earth", "moon"):
            return node_id
        el = self.elements.get(node_id)
        if el is None:
            raise KeyError(node_id)
        if el.parent.startswith("earth_moon_"):
            return "earth"
        if el.parent == "sun_earth_l1":
            return "sun"
        return el.parent

    def node_state(self, node_id: str, t_hours: float) -> Tuple[Vec, Vec]:
        n = self.nodes.get(node_id)
        el = self.elements.get(node_id)
        if n is None or el is None:
            raise KeyError(f"unknown node {node_id!r}")
        if node_id in ("earth", "moon"):
            return self.body_state(node_id, t_hours)
        if el.parent in LAGRANGE_SCALE or el.parent in LAGRANGE_ANGLE or el.parent == "sun_earth_l1":
            return self.body_state(el.parent, t_hours)
        if n.get("kind") == "surface":
            if node_id.startswith("earth_"):
                raise KeyError(f"{node_id} is an Earth spaceport; use astro.launch for surface launches")
            if el.parent == "sun":  # planet surface node == planet centre for planning
                return world_state(el, t_hours)
            pp, pv = self.body_state(el.parent, t_hours)
            oe = n["orbital_elements"]
            lat = math.radians(oe.get("lat_deg") or 0.0)
            lon = math.radians(oe.get("lon_deg") or 0.0)
            R = el.a
            return add(pp, (R * math.cos(lat) * math.cos(lon), R * math.sin(lat), R * math.cos(lat) * math.sin(lon))), pv
        if el.parent == "sun":
            return world_state(el, t_hours)
        pp, pv = self.body_state(el.parent, t_hours)
        rp, rv = world_state(el, t_hours)
        return add(pp, rp), add(pv, rv)

    def node_state_rel(self, node_id: str, t_hours: float, body: Optional[str] = None) -> Tuple[Vec, Vec]:
        """State relative to ``body`` (default: the node's central body)."""
        body = body or self.central_body(node_id)
        p, v = self.node_state(node_id, t_hours)
        bp, bv = self.body_state(body, t_hours)
        return sub(p, bp), sub(v, bv)


def load_ephemeris(catalog: dict) -> Ephemeris:
    return Ephemeris(catalog)
