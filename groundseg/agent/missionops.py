"""Mission physics & operations: pre-flight checklist, post-launch plan, thermal/power check.

Read-only.  Nothing here sends an action; every tool returns the exact action JSON to send and who
owns it (Engineering binds flight software, Launch buys/refuels/launches/deploys, Ops binds site
autonomy and sets policy).

Server rules this module encodes (SKILL.md v18.3 + measured receipts):

* Surface launches stage through a LOW parking shell.  ``launch_transit`` from ``earth_*`` straight
  to ``meo_ring`` is rejected ("cannot launch directly from surface ... stage through low parking
  orbit first", live t3110).  The onward leg is a second ``launch_transit`` from the parking node with
  ``tof_hours`` (receipt "Lambert departure asm-X: leo_return -> meo_ring (Δv 5092 m/s ...)").
* Earth-orbit transfer Δv (reproduces the server's 5092 m/s for leo_return -> meo_ring to 0.1 m/s):
  Hohmann burn at the low orbit + one combined plane-change/circularisation burn at the high orbit,
  the plane angle taken from both inclinations AND both RAANs of the catalog orbital elements.
* Server propellant rule (matches launch plane-change and Lambert receipts to 0.02 t):
  ``prop_t = (dry_remaining_t + payload_t) * (exp(dv / (Isp * g0)) - 1)``; after the ascent the
  remaining dry mass is the blueprint dry mass minus Stage 1 dry minus the fairing.
* Thermal bus (physics §4.3): ``Q_rad = P_rad * louver(T) * (T^4 - T_sink^4) / 9.19e9``,
  ``louver = clamp((T - 268) / 18, 0.045, 1)``, ``Q_mli = (0.011 + 0.00075 m) (T - T_env)``.
  Envelope: freeze < 218 K, cold derate < 238 K, nominal 238..345 K, throttle 345..410 K,
  runaway damage > 395 K.  Health-scaled radiator capacity is OUR assumption (measured: SunSat-1
  ran 281 K at health 1.0 and ran away > 395 K once health fell to ~0.25).
"""
from __future__ import annotations

import math
import re
from typing import Any, Optional

from ..astro.launch import EARTH_SHELLS, solve_azimuth
from ..daemon.control import propellant_requirements
from .tools import ToolSpec, _schema, _wrap

MU_EARTH_KM = 398_600.4418
G0 = 9.80665
EARTH_CENTRE_TO_SURFACE_KM = 6378.0      # catalog Earth-parent a minus this = altitude
PARKING_ALT_KM = 220.0                   # physics table: Earth parking_alt
LOW_ORBIT_MAX_ALT_KM = 2000.0
MAX_SPOT_TRADE_T = 500.0
SIM_HOURS_PER_TICK = 8.64

# physics §4.3 thermal envelope
T_FREEZE, T_COLD, T_NOMINAL_MAX, T_RUNAWAY = 218.0, 238.0, 345.0, 395.0
RAD_NORM = 9.190e9
CRYO_HEAT_PER_KW = 1.15
REPAIR_MARGIN = 0.15

# physics §4.3: sunlit fraction per tick; §4.3.3 beaming coupling
SUNLIT_FRACTION = {"leo_equatorial": 0.66, "leo_return": 0.66, "leo_freeflyer": 0.66, "sso_polar": 0.93,
                   "meo_ring": 0.86, "geo_ring": 0.98, "llo_depot": 0.60, "lunar_gateway": 1.0,
                   "eml4_shipyard": 1.0, "sel1_sentinel": 1.0, "eml2_halo": 1.0}
BEAM_COUPLING = {"geo_ring": 1.0, "meo_ring": 0.88, "sso_polar": 0.88, "leo_equatorial": 0.62,
                 "leo_return": 0.62, "leo_freeflyer": 0.62}
# fallback radiative sinks when the catalog node has no ambient_temp_k
T_SINK_FALLBACK = {"leo_equatorial": 212.0, "leo_return": 210.0, "leo_freeflyer": 210.0, "sso_polar": 198.0,
                   "meo_ring": 196.0, "geo_ring": 190.0}
# measured, data/groundseg.sqlite3 (another company, same server): health loss per tick
MEASURED_WEAR_PER_TICK = {"sso_polar": 0.025, "leo_freeflyer": 0.0016, "meo_ring": 0.0004}

_ORBIT_RE = re.compile(r"ORBIT ACHIEVED \((?P<flt>flt-[\w-]+)\).*?fuel rem (?P<fuel>[\d.]+)\s*t", re.S)
_ARRIVED_RE = re.compile(r"(?P<asm>\S+) arrived at (?P<node>[\w-]+) from (?P<src>[\w-]+)")
_DEPLOYED_RE = re.compile(r"deployed kit (?P<kit>\S+) as '(?P<label>[^']*)' \((?P<asm>[^)]+)\) at (?P<node>[\w-]+)")
_LAMBERT_RE = re.compile(r"Lambert departure (?P<asm>\S+): (?P<src>[\w-]+) -> (?P<dst>[\w-]+)")


# ===================================================================== pure physics
def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


def plane_angle_deg(i1: float, raan1: float, i2: float, raan2: float) -> float:
    r = math.radians
    c = math.cos(r(i1)) * math.cos(r(i2)) + math.sin(r(i1)) * math.sin(r(i2)) * math.cos(r(raan2 - raan1))
    return math.degrees(math.acos(clamp(c, -1.0, 1.0)))


def earth_transfer_dv_ms(a1_km: float, i1: float, raan1: float, a2_km: float, i2: float, raan2: float) -> float:
    """Server model of an Earth-orbit to Earth-orbit transfer (m/s).  Validated: leo_return -> meo_ring
    = 5092 m/s, as in four server receipts."""
    theta = math.radians(plane_angle_deg(i1, raan1, i2, raan2))
    lo, hi = min(a1_km, a2_km), max(a1_km, a2_km)
    if abs(hi - lo) < 1e-6:
        return 1000.0 * 2.0 * math.sqrt(MU_EARTH_KM / lo) * math.sin(theta / 2.0)
    at = (lo + hi) / 2.0
    vcl, vch = math.sqrt(MU_EARTH_KM / lo), math.sqrt(MU_EARTH_KM / hi)
    vtl = math.sqrt(MU_EARTH_KM * (2.0 / lo - 1.0 / at))
    vth = math.sqrt(MU_EARTH_KM * (2.0 / hi - 1.0 / at))
    burn_hi = math.sqrt(max(0.0, vth * vth + vch * vch - 2.0 * vth * vch * math.cos(theta)))
    return 1000.0 * (abs(vtl - vcl) + burn_hi)


def hohmann_tof_hours(a1_km: float, a2_km: float) -> float:
    at = (a1_km + a2_km) / 2.0
    return math.pi * math.sqrt(at ** 3 / MU_EARTH_KM) / 3600.0


def prop_needed_t(mass_t: float, dv_ms: float, isp_s: float) -> float:
    """Server rule: propellant = (dry + payload) * (exp(dv / ve) - 1)."""
    if isp_s <= 0:
        return math.inf
    return mass_t * (math.exp(dv_ms / (isp_s * G0)) - 1.0)


def dv_capacity_ms(fuel_t: float, mass_t: float, isp_s: float) -> float:
    if isp_s <= 0 or mass_t <= 0:
        return 0.0
    return isp_s * G0 * math.log(1.0 + max(0.0, fuel_t) / mass_t)


def louver(t_bus: float) -> float:
    return clamp((t_bus - 268.0) / 18.0, 0.045, 1.0)


def heat_rejected_kw(p_rad_kw: float, t_bus: float, t_sink: float, t_env: Optional[float] = None,
                     m_proxy: float = 0.0) -> float:
    q = p_rad_kw * louver(t_bus) * (t_bus ** 4 - t_sink ** 4) / RAD_NORM
    if t_env is not None:
        q += (0.011 + 0.00075 * m_proxy) * (t_bus - t_env)
    return q


def steady_bus_temp(heat_kw: float, p_rad_kw: float, t_sink: float, t_env: Optional[float] = None,
                    m_proxy: float = 0.0) -> float:
    """Bus temperature where rejection equals generation (bisection; rejection rises with T)."""
    lo, hi = t_sink, 3000.0
    if heat_kw <= heat_rejected_kw(p_rad_kw, lo, t_sink, t_env, m_proxy):
        return lo
    if heat_kw > heat_rejected_kw(p_rad_kw, hi, t_sink, t_env, m_proxy):
        return hi
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if heat_rejected_kw(p_rad_kw, mid, t_sink, t_env, m_proxy) < heat_kw:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def thermal_regime(t: float) -> str:
    if t > T_RUNAWAY:
        return "runaway"
    if t > T_NOMINAL_MAX:
        return "throttle"
    if t < T_FREEZE:
        return "freeze_damage"
    if t < T_COLD:
        return "cold_derate"
    return "nominal"


# ===================================================================== catalog helpers
def catalog_node(catalog: Optional[dict], node_id: str) -> Optional[dict]:
    for n in (catalog or {}).get("nodes") or []:
        if isinstance(n, dict) and n.get("id") == node_id:
            return n
    return None


def node_elements(catalog: Optional[dict], node_id: str) -> Optional[dict]:
    """{"a_km", "inc_deg", "raan_deg", "parent", "period_h"} from the catalog, EARTH_SHELLS fallback."""
    n = catalog_node(catalog, node_id)
    oe = (n or {}).get("orbital_elements") or {}
    a, inc = _num(oe.get("a")), _num(oe.get("inc_deg"))
    if a is not None and inc is not None and oe.get("parent"):
        return {"a_km": a, "inc_deg": inc, "raan_deg": _num(oe.get("lon_asc_node_deg")) or 0.0,
                "parent": oe.get("parent"), "period_h": _num(oe.get("period_hours"))}
    if node_id in EARTH_SHELLS:
        alt, inc = EARTH_SHELLS[node_id]
        a = EARTH_CENTRE_TO_SURFACE_KM + alt
        return {"a_km": a, "inc_deg": inc, "raan_deg": 0.0, "parent": "earth",
                "period_h": 2 * math.pi * math.sqrt(a ** 3 / MU_EARTH_KM) / 3600.0, "raan_unknown": True}
    return None


def is_low_parking(catalog: Optional[dict], node_id: str) -> bool:
    el = node_elements(catalog, node_id)
    return bool(el and el["parent"] == "earth" and el["a_km"] - EARTH_CENTRE_TO_SURFACE_KM <= LOW_ORBIT_MAX_ALT_KM)


def low_parking_shells(catalog: Optional[dict]) -> list[str]:
    ids = [n.get("id") for n in (catalog or {}).get("nodes") or [] if isinstance(n, dict)]
    out = [i for i in ids if i and is_low_parking(catalog, i)]
    return out or [k for k in EARTH_SHELLS if is_low_parking(None, k)]


def onward_dv_ms(catalog: Optional[dict], src: str, dst: str) -> Optional[float]:
    a, b = node_elements(catalog, src), node_elements(catalog, dst)
    if not a or not b or a["parent"] != "earth" or b["parent"] != "earth":
        return None
    return earth_transfer_dv_ms(a["a_km"], a["inc_deg"], a["raan_deg"], b["a_km"], b["inc_deg"], b["raan_deg"])


def onward_tof_hours(catalog: Optional[dict], src: str, dst: str) -> Optional[float]:
    a, b = node_elements(catalog, src), node_elements(catalog, dst)
    if not a or not b or a["parent"] != "earth" or b["parent"] != "earth":
        return None
    return round(hohmann_tof_hours(a["a_km"], b["a_km"]), 3)


def choose_parking(spaceport: dict, destination: str, catalog: Optional[dict]) -> Optional[dict]:
    """Cheapest low parking shell for a surface launch to ``destination``: launch plane change (burned
    by the upper stage at insertion) + onward transfer Δv; market hubs win ties."""
    best = None
    for shell in low_parking_shells(catalog):
        el = node_elements(catalog, shell)
        try:
            sol = solve_azimuth(spaceport, shell, target_inc_deg=el["inc_deg"],
                                alt_km=el["a_km"] - EARTH_CENTRE_TO_SURFACE_KM)
        except Exception:
            continue
        onward = onward_dv_ms(catalog, shell, destination)
        total = sol.plane_change_dv_ms + (onward or 0.0)
        hub = bool((catalog_node(catalog, shell) or {}).get("is_market_hub"))
        key = (round(total, 1), not hub, shell)
        if best is None or key < best["_key"]:
            best = {"_key": key, "parking": shell, "azimuth": sol, "launch_plane_change_dv_ms": sol.plane_change_dv_ms,
                    "onward_dv_ms": onward, "total_dv_ms": total}
    if best:
        best.pop("_key")
    return best


# ===================================================================== blueprint helpers
def stage_list(bp: Optional[dict]) -> list[dict]:
    return [s for s in (bp or {}).get("stages") or [] if isinstance(s, dict)]


def has_propulsion(bp: Optional[dict]) -> bool:
    return any((_num(s.get("propellant_mass_t")) or 0) > 0 for s in stage_list(bp))


def upper_isp(bp: Optional[dict]) -> Optional[float]:
    for k in ("high_thrust_isp_s", "isp_s"):
        v = _num((bp or {}).get(k))
        if v and v > 0:
            return v
    return None


def post_ascent_dry_t(bp: Optional[dict]) -> Optional[float]:
    """Dry mass left in orbit: blueprint dry - Stage 1 dry (multi-stage) - fairing."""
    dry = _num((bp or {}).get("dry_mass_t"))
    if dry is None:
        return None
    stages = stage_list(bp)
    if len(stages) > 1:
        dry -= _num(stages[0].get("dry_mass_t")) or 0.0
    dry -= _num(((bp or {}).get("fairing") or {}).get("mass_t")) or 0.0
    return max(0.0, dry)


def upper_stage_capacity_t(bp: Optional[dict]) -> float:
    stages = stage_list(bp)
    return sum(_num(s.get("propellant_mass_t")) or 0.0 for s in (stages[1:] if len(stages) > 1 else stages))


def onward_leg_budget(bp: Optional[dict], payload_t: float, dv_ms: Optional[float],
                      residual_fuel_t: Optional[float] = None) -> Optional[dict]:
    """Propellant the vehicle must still hold after the ascent to fly the onward leg (server rule)."""
    dry, isp = post_ascent_dry_t(bp), upper_isp(bp)
    if dry is None or isp is None or dv_ms is None:
        return None
    mass = dry + payload_t
    need = prop_needed_t(mass, dv_ms, isp)
    out = {"dv_ms": round(dv_ms, 1), "isp_s": round(isp, 2), "dry_after_ascent_t": round(dry, 3),
           "payload_t": round(payload_t, 3), "prop_needed_t": round(need, 2),
           "upper_stage_capacity_t": round(upper_stage_capacity_t(bp), 2)}
    if residual_fuel_t is not None:
        out["residual_fuel_t"] = round(residual_fuel_t, 2)
        out["dv_available_ms"] = round(dv_capacity_ms(residual_fuel_t, mass, isp), 1)
        out["shortfall_t"] = round(max(0.0, need - residual_fuel_t), 2)
        out["feasible"] = residual_fuel_t >= need
    else:
        out["feasible"] = None
    return out


# ===================================================================== tools
class MissionOps:
    def __init__(self, state):
        self.state = state

    def _snap(self) -> dict:
        snap = None
        try:
            snap = self.state.cached_snapshot()
        except Exception:
            snap = None
        return snap if isinstance(snap, dict) else {}

    def _catalog(self) -> dict:
        try:
            return self.state.catalog() or {}
        except Exception:
            return {}

    def thermal_power_check(self, blueprint: Optional[str] = None, assembly_id: Optional[str] = None,
                            node: Optional[str] = None, health: Optional[float] = None,
                            duty_cycle: float = 1.0, cryocooler_kw: float = 0.0) -> dict:
        snap, catalog = self._snap(), self._catalog()
        bps = snap.get("blueprints") or {}
        asm = None
        if assembly_id:
            asm = (snap.get("assemblies") or {}).get(assembly_id)
            if asm is None:
                raise ValueError(f"unknown assembly {assembly_id!r}")
            blueprint = blueprint or asm.get("blueprint_id")
            node = node or asm.get("node_id")
            if health is None:
                health = _num(asm.get("health"))
        if not blueprint:
            raise ValueError("blueprint or assembly_id is required")
        bp = bps.get(blueprint) if isinstance(bps.get(blueprint), dict) else next(
            (b for b in bps.values() if isinstance(b, dict) and str(b.get("name", "")).lower() == blueprint.lower()),
            None)
        if bp is None:
            raise ValueError(f"unknown blueprint {blueprint!r}")
        node = node or "meo_ring"
        health = 1.0 if health is None else clamp(float(health), 0.0, 1.0)
        mods = {m.get("kind"): m for m in catalog.get("modules") or [] if isinstance(m, dict)}
        heat = _num(bp.get("base_heat_gen_kw")) or 0.0
        frame_heat = _num((mods.get(bp.get("frame")) or {}).get("heat_gen_kw")) or 0.0
        p_rad = _num(bp.get("heat_reject_kw")) or 0.0
        cat_node = catalog_node(catalog, node) or {}
        t_sink = _num(cat_node.get("ambient_temp_k")) or T_SINK_FALLBACK.get(node, 200.0)
        m_proxy = _num(bp.get("dry_mass_t")) or 0.0

        def temp(duty: float, h: float) -> float:
            q = frame_heat + (heat - frame_heat) * duty + CRYO_HEAT_PER_KW * cryocooler_kw
            return steady_bus_temp(q, p_rad * h, t_sink, t_sink, m_proxy)

        t = temp(duty_cycle, health)
        max_duty = 0.0
        for i in range(151):
            d = i / 100.0
            if temp(d, health) <= T_NOMINAL_MAX:
                max_duty = d
        lo, hi = 0.0, 1.0
        if temp(duty_cycle, 1.0) > T_NOMINAL_MAX:
            min_health = None
        else:
            for _ in range(40):
                mid = (lo + hi) / 2
                if temp(duty_cycle, mid) <= T_NOMINAL_MAX:
                    hi = mid
                else:
                    lo = mid
            min_health = round(hi, 3)
        sunlit = SUNLIT_FRACTION.get(node, 0.75)
        solar = _num(bp.get("power_gen_solar_kw")) or 0.0
        nuclear = _num(bp.get("power_gen_nuclear_kw")) or 0.0
        draw = _num(bp.get("base_power_draw_kw")) or 0.0
        battery = _num(bp.get("battery_capacity_kwh")) or 0.0
        el = node_elements(catalog, node) or {}
        period = el.get("period_h") or 1.5
        eclipse_kwh = draw * (1 - sunlit) * period
        flags = []
        regime = thermal_regime(t)
        if regime != "nominal":
            flags.append(f"steady bus {t:.0f} K at duty {duty_cycle:g}, health {health:g}: {regime}")
        if max_duty < 1.0:
            flags.append(f"cap duty_cycle at {max_duty:.2f} to stay <= 345 K at health {health:g}")
        if battery < eclipse_kwh:
            flags.append(f"battery {battery:.0f} kWh < eclipse draw {eclipse_kwh:.0f} kWh per orbit")
        if solar * sunlit + nuclear < draw:
            flags.append("average generation below bus draw")
        spt = sum(1 for m in bp.get("modules") or [] if m == "solar_power_transmitter")
        beam = None
        if spt:
            price = _num(((catalog.get("macro_economy") or {}).get("sectors") or {}).get("beamed_energy", {})
                         .get("clearing_price_usd")) or 480.0
            mwh = spt * 420.0 * BEAM_COUPLING.get(node, 0.62) * sunlit * duty_cycle * SIM_HOURS_PER_TICK / 1000.0
            beam = {"mwh_per_tick": round(mwh, 3), "price_usd_per_mwh": round(price, 2),
                    "usd_per_tick_est": round(mwh * price, 0)}
        wear = MEASURED_WEAR_PER_TICK.get(node)
        return {"blueprint": bp.get("name", blueprint), "node": node, "t_sink_k": t_sink, "health": health,
                "duty_cycle": duty_cycle, "heat_gen_kw": heat, "radiator_kw": p_rad,
                "steady_bus_temp_k": round(t, 1), "regime": regime,
                "max_duty_nominal": max_duty, "min_health_nominal": min_health,
                "repair_below_health": None if min_health is None else round(min(1.0, min_health + REPAIR_MARGIN), 3),
                "power": {"avg_generation_kw": round(solar * sunlit + nuclear, 1), "draw_kw": draw,
                          "sunlit_fraction": sunlit, "eclipse_draw_kwh_per_orbit": round(eclipse_kwh, 1),
                          "battery_kwh": battery},
                "beamed_energy": beam, "measured_wear_per_tick": wear, "flags": flags,
                "model": "physics §4.3 Stefan-Boltzmann/louver/MLI; radiator scaled by health (assumption); "
                         "±20 K vs measured (SunSat-1 sso 281 K, SunTug meo 288-300 K)"}

    def preflight_checklist(self, assembly_id: str, destination: str, kits: list,
                            residual_fuel_t: Optional[float] = None) -> dict:
        from .launch import LaunchPlanner
        p = LaunchPlanner(self.state).plan(destination, kits, vehicle_assembly_id=assembly_id,
                                           residual_fuel_t=residual_fuel_t)
        steps = []
        for a in p.prerequisites:
            steps.append({"owner": "engineering", "action": a, "why": "ascent program must be bound (no autopilot)"})
        for a in p.actions:
            if a["kind"] == "launch_transit":
                continue
            steps.append({"owner": "launch", "action": a,
                          "why": "propellant buy" if a["kind"] == "spot_trade" else a["kind"]})
        launch = next((a for a in p.actions if a["kind"] == "launch_transit"), None)
        if not p.weather.get("go"):
            steps.append({"owner": "launch", "action": None,
                          "why": f"hold for weather: clearance={p.weather.get('clearance')}, next clear in "
                                 f"{p.weather.get('next_clear_eta_ticks')} ticks"})
        if launch:
            steps.append({"owner": "launch", "action": launch, "why": "launch to " + p.launch_node})
        for a in p.followups:
            steps.append({"owner": "launch", "action": a, "why": "after arrival (wait for the receipt/event)"})
        return {"ready_to_launch": p.ok and bool(p.weather.get("go")), "blocking": p.problems,
                "ordered_steps": steps, "est_cost": p.est_cost, "launch_node": p.launch_node,
                "destination": destination, "notes": p.notes}


def missionops_tools(ops: MissionOps) -> list[ToolSpec]:
    S = {"type": "string"}

    def thermal(a: dict) -> Any:
        return ops.thermal_power_check(a.get("blueprint"), a.get("assembly_id"), a.get("node"),
                                       _num(a.get("health")), _num(a.get("duty_cycle")) or 1.0
                                       if a.get("duty_cycle") is None else float(a["duty_cycle"]),
                                       _num(a.get("cryocooler_kw")) or 0.0)

    def preflight(a: dict) -> Any:
        if not a.get("assembly_id") or not a.get("destination"):
            raise ValueError("assembly_id and destination are required")
        return ops.preflight_checklist(a["assembly_id"], a["destination"], a.get("kits") or [],
                                       _num(a.get("residual_fuel_t")))

    specs = [
        ("thermal_power_check", "Steady-state bus temperature, thermal regime, max duty_cycle <= 345 K, minimum "
         "health before repair, power/eclipse balance and beamed-energy $/tick for a blueprint (id or name) or "
         "assembly at a node (default meo_ring). Flags designs that overheat.",
         _schema({"blueprint": S, "assembly_id": S, "node": S, "health": {"type": "number"},
                  "duty_cycle": {"type": "number"}, "cryocooler_kw": {"type": "number"}}), thermal),
        ("preflight_checklist", "Ordered pre-launch steps from live state for a vehicle: Engineering's "
         "bind_flight_software, propellant buys + refuel, weather hold, launch_transit to the right parking shell, "
         "onward leg and deploy followups, with blocking problems and the exact action JSON for each step.",
         _schema({"assembly_id": S, "destination": S, "kits": {"type": "array", "items": S},
                  "residual_fuel_t": {"type": "number"}}, ["assembly_id", "destination"]), preflight),
    ]
    return [ToolSpec(n, d, s, _wrap(f)) for n, d, s, f in specs]
