"""Local white-box 0.5 s polar 2D RK4 flight twin (/docs/physics §4).

Covers ``ascent`` (with optional chained ``booster_landing`` of a reusable
Stage 1) and standalone ``booster_landing``.  Equations, atmosphere, wind,
drag, nozzle back-pressure, throttle floor, RUD limits and success criteria are
transcribed from the ICD; anything the ICD leaves implicit is listed in
ASSUMPTIONS so a HITL run can confirm or correct it.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

G0 = 9.80665
DT = 0.5

ASSUMPTIONS = [
    "frame/extra blueprint dry mass (dry_mass_t - sum(stage dry) - fairing) rides on the last stage",
    "g_load = |thrust + aero| / (m * g0) (sensed acceleration)",
    "v_rel_tangential_ms = v_t - v_rot * r / R (surface-relative tangential)",
    "heat flux for faired ascent is not limited",
    "booster_landing begins at the stage_sep state with the S1 fuel left over",
    "drag acts opposite the air-relative velocity",
]

BODIES = {
    "earth": dict(g0=9.80665, R=6_371_000.0, mu=3.986004418e14, temp0=288.0, rho0=1.225, H=8400.0,
                  atm_top=110_000.0, k_sg=1.7415e-4, p0=101_325.0, gamma_R=401.8, parking_alt=220_000.0,
                  wind=(11500.0, 4200.0, 26.0)),
}


@dataclass
class Stage:
    name: str
    propellant: str
    prop_t: float
    dry_t: float
    engines: int
    thrust_kn: float  # per engine, vacuum
    eps: float
    reusable: bool

    BASE_ISP = {"kerolox": 342.0, "methalox": 378.0, "hydrolox": 455.0, "lh2_ntp": 880.0, "xenon_hall": 2900.0}

    @property
    def isp_vac(self) -> float:
        eps_norm = min(1.0, max(0.0, math.log(self.eps / 8.0) / math.log(15.0)))
        return self.BASE_ISP[self.propellant] * (0.91 + 0.13 * eps_norm)

    @classmethod
    def from_spec(cls, s: dict) -> "Stage":
        return cls(s["name"], s["propellant"], float(s["propellant_mass_t"]), float(s.get("dry_mass_t") or 0.0),
                   int(s["engine_count"]), float(s["thrust_per_engine_kn"]), float(s["nozzle_expansion_ratio"]),
                   bool(s.get("reusable", False)))


@dataclass
class Vehicle:
    stages: List[Stage]
    fairing_mass_t: float = 0.0
    fairing_d: float = 0.0
    fairing_l: float = 0.0
    max_q_pa: float = 52_000.0
    extra_dry_t: float = 0.0

    @classmethod
    def from_blueprint(cls, bp: dict) -> "Vehicle":
        stages = [Stage.from_spec(s) for s in bp["stages"]]
        fr = bp.get("fairing") or {}
        fm = float(fr.get("mass_t") or 0.0)
        extra = max(0.0, float(bp.get("dry_mass_t", 0.0)) - sum(s.dry_t for s in stages) - fm)
        return cls(stages, fm, float(fr.get("diameter_m") or 0.0), float(fr.get("length_m") or 0.0),
                   float(fr.get("max_q_pa") or 52_000.0), extra)


@dataclass
class FlightResult:
    phase: str
    outcome: str
    diagnostic: str
    flight_time_s: float
    peak_q_pa: float = 0.0
    peak_g: float = 0.0
    peak_mach: float = 0.0
    apoapsis_m: float = float("nan")
    periapsis_m: float = float("nan")
    ecc: float = float("nan")
    propellant_remaining_t: float = 0.0
    booster: Optional["FlightResult"] = None
    touchdown_ms: float = float("nan")
    downrange_m: float = 0.0
    pad_error_m: float = float("nan")
    events: List[str] = field(default_factory=list)
    trace: List[dict] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return self.outcome == "success"


def orbit_elements(r: float, vr: float, vt: float, mu: float, R: float):
    E = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    e = math.sqrt(max(0.0, 1.0 + 2.0 * E * h * h / (mu * mu)))
    if E >= 0:
        return float("inf"), float("nan"), e
    a = -mu / (2.0 * E)
    return a * (1 + e) - R, a * (1 - e) - R, e


class Atmosphere:
    def __init__(self, body: dict, elevation_m: float, atm_disp: float, wind_disp: float, live_shear: float):
        self.b, self.elev, self.atm_disp, self.wind_disp, self.shear = body, elevation_m, atm_disp, wind_disp, live_shear

    def h_asl(self, alt: float) -> float:
        return max(0.0, alt) + max(0.0, self.elev)

    def props(self, alt: float):
        b = self.b
        h = self.h_asl(alt)
        if h >= b["atm_top"]:
            return 0.0, 0.0, 300.0
        H = b["H"] * (1.04 if h < 12_000.0 else 0.90)
        tau = min(1.0, max(0.0, (b["atm_top"] - h) / 6000.0))
        f = math.exp(-h / H) * tau * self.atm_disp
        T = max(190.0, b["temp0"] - 0.0055 * min(h, 12_000.0))
        return b["rho0"] * f, b["p0"] * f, max(180.0, math.sqrt(b["gamma_R"] * T))

    def wind(self, alt: float, booster: bool = False) -> float:
        h = self.h_asl(alt)
        peak, width, amp = self.b["wind"]
        z = (h - peak) / width
        if booster:
            return 0.0
        if self.shear != 0.0:
            sign = -1.0 if self.wind_disp < -0.15 else 1.0
            fade = min(1.0, max(0.0, (self.b["atm_top"] - h) / 35_000.0))
            return sign * self.shear * (0.32 + 0.68 * math.exp(-0.5 * z * z)) * fade * (1.0 + 0.10 * self.wind_disp)
        return self.wind_disp * amp * math.exp(-0.5 * z * z)


def ascent_cd(mach: float, fairing_attached: bool, d: float, l: float) -> float:
    f = min(12.0, max(1.5, l / d)) if d > 0 and l > 0 else 2.8
    cd = min(0.34, max(0.14, 0.34 / math.sqrt(f)))
    cd += 0.28 * math.exp(-((mach - 1.05) / 0.32) ** 2)
    if mach > 1.25:
        cd += 0.13 / math.sqrt(max(0.3, mach * mach - 0.85))
    return cd * (1.0 if fairing_attached else 2.75)


def nozzle(p_amb: float, eps: float):
    loss = min(0.72, max(0.0, (p_amb / 101_325.0) * (0.045 + 0.0072 * eps)))
    return max(0.20, 1.0 - loss)


@dataclass
class SimConfig:
    spaceport: dict
    azimuth_deg: float
    target_alt_m: float = 220_000.0
    payload_t: float = 0.0
    live_wind_shear_ms: float = 0.0
    seed: Optional[int] = None
    max_time_s: float = 1800.0
    body: str = "earth"
    record_every: int = 10


class FlightSim:
    """One RK4 flight.  ``program`` is the VM-loaded ``step`` callable."""

    def __init__(self, vehicle: Vehicle, cfg: SimConfig):
        self.v, self.cfg = vehicle, cfg
        self.b = BODIES[cfg.body]
        rng = random.Random(cfg.seed) if cfg.seed is not None else None
        self.atm_disp = rng.uniform(0.985, 1.015) if rng else 1.0
        self.thrust_disp = rng.uniform(0.990, 1.010) if rng else 1.0
        self.wind_disp = rng.uniform(-1.0, 1.0) if rng else 0.0
        self.atm = Atmosphere(self.b, float(cfg.spaceport.get("elevation_m", 0.0)), self.atm_disp, self.wind_disp,
                              cfg.live_wind_shear_ms)
        lat = math.radians(float(cfg.spaceport["lat_deg"]))
        self.v_rot = 465.1 * math.cos(lat) * math.sin(math.radians(cfg.azimuth_deg))

    # ----- common physics -------------------------------------------------
    def _deriv(self, s, F, pitch_rad, m, cd_fn, aref, booster=False):
        r, th, vr, vt = s
        R, mu = self.b["R"], self.b["mu"]
        alt = r - R
        rho, p_amb, a_snd = self.atm.props(alt)
        v_air_t = vt - self.v_rot * (r / R) - self.atm.wind(alt, booster)
        v_air = math.hypot(vr, v_air_t)
        mach = v_air / a_snd
        D = 0.5 * rho * v_air * v_air * cd_fn(mach) * aref
        Dr = -D * vr / v_air if v_air > 1e-6 else 0.0
        Dt = -D * v_air_t / v_air if v_air > 1e-6 else 0.0
        Fr, Ft = F * math.sin(pitch_rad), F * math.cos(pitch_rad)
        return (vr, vt / r - self.v_rot / R, (Fr + Dr) / m - mu / (r * r) + vt * vt / r, (Ft + Dt) / m - vr * vt / r)

    def _rk4(self, s, *args):
        k1 = self._deriv(s, *args)
        k2 = self._deriv(tuple(s[i] + 0.5 * DT * k1[i] for i in range(4)), *args)
        k3 = self._deriv(tuple(s[i] + 0.5 * DT * k2[i] for i in range(4)), *args)
        k4 = self._deriv(tuple(s[i] + DT * k3[i] for i in range(4)), *args)
        return tuple(s[i] + DT / 6.0 * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]) for i in range(4))

    def _aero(self, s, booster=False):
        r, th, vr, vt = s
        R = self.b["R"]
        alt = r - R
        rho, p_amb, a_snd = self.atm.props(alt)
        v_air_t = vt - self.v_rot * (r / R) - self.atm.wind(alt, booster)
        v_air = math.hypot(vr, v_air_t)
        return alt, rho, p_amb, a_snd, v_air_t, v_air

    def _telem(self, phase, t, s, m, stage: Stage, stage_fuel, fairing, F, D, pitch_rad, extra=None):
        r, th, vr, vt = s
        R, mu = self.b["R"], self.b["mu"]
        alt, rho, p_amb, a_snd, v_air_t, v_air = self._aero(s, phase == "booster_landing")
        fpa = math.atan2(vr, v_air_t) if v_air > 15.0 else math.pi / 2
        aoa = min(math.pi, abs(pitch_rad - fpa)) if v_air > 40.0 else 0.0
        eta = nozzle(p_amb, stage.eps)
        v_surf_t = vt - self.v_rot * (r / R)
        tl = {
            "phase": phase, "body_id": self.cfg.body, "t": t, "alt_m": alt, "r_m": r, "body_radius_m": R,
            "body_mu_m3_s2": mu, "body_g_ms2": self.b["g0"], "gravity_ms2": self.b["g0"], "local_g_ms2": mu / (r * r),
            "rot_vel_ms": self.v_rot, "escape_vel_ms": math.sqrt(2 * mu / r), "target_alt_m": self.cfg.target_alt_m,
            "downrange_m": th * R, "pad_error_m": abs(th * R), "v_radial_ms": vr, "v_tangential_ms": vt,
            "v_rel_tangential_ms": v_surf_t, "v_surface_ms": math.hypot(vr, v_surf_t), "v_air_ms": v_air,
            "wind_shear_ms": self.cfg.live_wind_shear_ms, "orbital_speed_ms": math.hypot(vr, vt),
            "speed_ms": math.hypot(vr, vt) if phase == "ascent" else math.hypot(vr, v_surf_t),
            "mach": v_air / a_snd, "dyn_pressure_pa": 0.5 * rho * v_air * v_air,
            "max_q_limit_pa": self.v.max_q_pa if fairing else (14_000.0 if alt < self.b["atm_top"] else self.v.max_q_pa),
            "aoa_deg": math.degrees(aoa), "atm_pressure_pa": p_amb, "heat_flux_wm2": 0.0,
            "convective_heat_wm2": 0.0, "radiative_heat_wm2": 0.0, "ablator_remaining_t": 0.0,
            "g_load": (abs(F) + abs(D)) / (m * 1000.0 * G0) if m > 0 else 0.0, "mass_t": m,
            "stage_fuel_t": stage_fuel, "engine_count": stage.engines, "single_engine_thrust_kn": stage.thrust_kn,
            "min_throttle": 0.32, "max_thrust_kn": stage.engines * stage.thrust_kn * eta * self.thrust_disp,
            "isp_eff_s": stage.isp_vac * eta, "nozzle_eps": stage.eps, "fairing_attached": fairing,
        }
        if extra:
            tl.update(extra)
        return tl, aoa, eta, rho, v_air, a_snd

    @staticmethod
    def _throttle(cmd: dict, stage: Stage):
        thr = float(cmd.get("throttle", 0.0) or 0.0)
        if thr < 0.01:
            return 0.0, stage.engines
        ae = int(cmd.get("active_engines", stage.engines) or stage.engines)
        ae = max(1, min(stage.engines, ae))
        return min(1.0, max(0.32, thr)), ae

    # ----- ascent ---------------------------------------------------------
    def run_ascent(self, program: Callable, booster_program: Optional[Callable] = None) -> FlightResult:
        b, v = self.b, self.v
        R, mu = b["R"], b["mu"]
        st = [Stage(**s.__dict__) for s in v.stages]
        fuel = [s.prop_t for s in st]
        si = 0
        fairing = v.fairing_mass_t > 0
        s = (R, 0.0, 0.0, self.v_rot)
        mem: dict = {}
        res = FlightResult("ascent", "timeout", "", 0.0)
        target_alt = max(self.cfg.target_alt_m, b["atm_top"] + 35_000.0)
        min_peri = b["atm_top"] + 35_000.0
        t = 0.0
        F = D = 0.0
        pitch_rad = math.pi / 2
        sep_state = None
        jettison_in_atm = False
        while t < self.cfg.max_time_s:
            m_t = sum(st[i].dry_t + fuel[i] for i in range(si, len(st))) + v.extra_dry_t + self.cfg.payload_t + \
                (v.fairing_mass_t if fairing else 0.0)
            stage = st[si]
            tl, aoa, eta, rho, v_air, a_snd = self._telem("ascent", t, s, m_t, stage, fuel[si], fairing, F, D, pitch_rad,
                                                           {"stage_idx": si})
            try:
                cmd = program(tl, mem) or {}
            except Exception as e:  # runtime VmError
                res.outcome, res.diagnostic = "vm_error", f"T+{t:.1f}s {type(e).__name__}: {e}"
                break
            pitch_deg = max(-90.0, min(90.0, float(cmd.get("pitch_deg", 90.0))))
            pitch_rad = math.radians(pitch_deg)
            if cmd.get("fairing_jettison") and fairing:
                fairing = False
                jettison_in_atm = tl["alt_m"] < b["atm_top"]
                res.events.append(f"T+{t:.1f}s fairing jettison at {tl['alt_m']/1000:.1f} km")
            if cmd.get("stage_sep") and si < len(st) - 1:
                res.events.append(f"T+{t:.1f}s Stage {si+1} separation ({fuel[si]:.1f} t left)")
                if si == 0:
                    sep_state = (t, s, fuel[0])
                si += 1
                continue
            thr, ae = self._throttle(cmd, stage)
            alt = s[0] - R
            _, p_amb, _ = self.atm.props(alt)
            eta = nozzle(p_amb, stage.eps)
            F = stage.engines * stage.thrust_kn * 1000.0 * eta * self.thrust_disp * thr * (ae / stage.engines) if fuel[si] > 0 else 0.0
            mdot = F / (stage.isp_vac * eta * G0) / 1000.0  # t/s
            q = 0.5 * rho * v_air * v_air
            res.peak_q_pa = max(res.peak_q_pa, q)
            res.peak_mach = max(res.peak_mach, v_air / a_snd)
            cd_fn = lambda M: ascent_cd(M, fairing, v.fairing_d, v.fairing_l)
            aref = math.pi * (max(1.0, v.fairing_d) / 2.0) ** 2 if v.fairing_d > 0 else 16.0
            D = q * cd_fn(v_air / a_snd) * aref
            gl = (F + D) / (m_t * 1000.0 * G0)
            res.peak_g = max(res.peak_g, gl)
            qlim = v.max_q_pa if not (jettison_in_atm and alt < b["atm_top"]) else 14_000.0
            if not fairing and jettison_in_atm and alt < b["atm_top"]:
                qlim = 14_000.0
            if q > qlim:
                res.outcome, res.diagnostic = "rud", f"T+{t:.1f}s RUD: Max-Q {q:.0f} Pa > {qlim:.0f} Pa"
                break
            if q > 5000.0 and q * math.sin(aoa) > 0.30 * qlim:
                res.outcome, res.diagnostic = "rud", f"T+{t:.1f}s RUD: aero bending Q*sin(aoa)={q*math.sin(aoa):.0f} Pa (aoa {math.degrees(aoa):.1f} deg)"
                break
            if gl > 13.0:
                res.outcome, res.diagnostic = "rud", f"T+{t:.1f}s RUD: axial load {gl:.1f} g"
                break
            apo, peri, ecc = orbit_elements(s[0], s[2], s[3], mu, R)
            if thr < 0.01 and t > 1.0:
                if peri >= min_peri and ecc < 0.22 and apo < 4 * target_alt:
                    res.outcome = "success"
                    res.diagnostic = f"Orbit achieved at T+{t:.1f}s: {peri/1000:.1f} x {apo/1000:.1f} km"
                    res.events.append(f"T+{t:.1f}s SECO - stable orbit")
                    res.apoapsis_m, res.periapsis_m, res.ecc = apo, peri, ecc
                    break
            if t % (DT * self.cfg.record_every) < 1e-9:
                res.trace.append({"t": t, "alt_km": alt / 1000, "vr": s[2], "vt": s[3], "q": q, "g": gl, "pitch": pitch_deg,
                                  "thr": thr, "stage": si, "fuel": fuel[si], "apo_km": apo / 1000, "peri_km": peri / 1000})
            s = self._rk4(s, F, pitch_rad, m_t * 1000.0, cd_fn, aref)
            fuel[si] = max(0.0, fuel[si] - mdot * DT)
            t += DT
            if s[0] < R - 1.0:
                res.outcome, res.diagnostic = "crash", f"T+{t:.1f}s impacted terrain"
                break
            if fuel[si] <= 0 and si == len(st) - 1 and thr > 0:
                apo, peri, ecc = orbit_elements(s[0], s[2], s[3], mu, R)
                if not (peri >= min_peri):
                    pass  # keep coasting; program must still command SECO
        res.flight_time_s = t
        res.propellant_remaining_t = fuel[-1]
        if math.isnan(res.apoapsis_m):
            res.apoapsis_m, res.periapsis_m, res.ecc = orbit_elements(s[0], s[2], s[3], mu, R)
        if sep_state and booster_program and st[0].reusable and sep_state[2] > 0.1:
            res.booster = self.run_booster_landing(booster_program, st[0], sep_state[1], sep_state[2], t0=sep_state[0])
        return res

    # ----- booster landing ------------------------------------------------
    def run_booster_landing(self, program: Callable, stage: Stage, s0=None, fuel0: Optional[float] = None,
                            t0: float = 0.0) -> FlightResult:
        b = self.b
        R, mu = b["R"], b["mu"]
        if s0 is None:  # standalone stand start (/docs/flight-vm §4.1)
            s0 = (R + 62_000.0, 95_000.0 / R, 380.0, self.v_rot + 1550.0)
        fuel = stage.prop_t * 0.12 if fuel0 is None else fuel0
        s = s0
        mem: dict = {}
        res = FlightResult("booster_landing", "timeout", "", 0.0)
        aref = min(28.0, max(7.0, 6.5 + 0.045 * stage.prop_t))
        cd_fn = lambda M: 1.15
        t = t0
        F = D = 0.0
        pitch_rad = math.pi / 2
        while t < t0 + self.cfg.max_time_s:
            m_t = stage.dry_t + fuel
            tl, aoa, eta, rho, v_air, a_snd = self._telem("booster_landing", t, s, m_t, stage, fuel, False, F, D, pitch_rad,
                                                           {"stage_idx": 0})
            try:
                cmd = program(tl, mem) or {}
            except Exception as e:
                res.outcome, res.diagnostic = "vm_error", f"T+{t:.1f}s {type(e).__name__}: {e}"
                break
            pitch_rad = math.radians(max(-180.0, min(180.0, float(cmd.get("pitch_deg", 90.0)))))
            thr, ae = self._throttle(cmd, stage)
            alt = s[0] - R
            _, p_amb, _ = self.atm.props(alt)
            eta = nozzle(p_amb, stage.eps)
            F = stage.engines * stage.thrust_kn * 1000.0 * eta * self.thrust_disp * thr * (ae / stage.engines) if fuel > 0 else 0.0
            mdot = F / (stage.isp_vac * eta * G0) / 1000.0
            q = 0.5 * rho * v_air * v_air
            D = q * 1.15 * aref
            gl = (F + D) / (m_t * 1000.0 * G0)
            res.peak_q_pa, res.peak_g = max(res.peak_q_pa, q), max(res.peak_g, gl)
            if q > 72_000.0:
                res.outcome, res.diagnostic = "rud", f"T+{t:.1f}s booster RUD: Q {q:.0f} Pa > 72 kPa"
                break
            if gl > 14.5:
                res.outcome, res.diagnostic = "rud", f"T+{t:.1f}s booster RUD: load {gl:.1f} g"
                break
            if t % (DT * self.cfg.record_every) < 1e-9:
                res.trace.append({"t": t, "alt_km": alt / 1000, "vr": s[2], "vs": tl["v_surface_ms"], "q": q,
                                  "pitch": math.degrees(pitch_rad), "thr": thr, "fuel": fuel, "dr_km": tl["downrange_m"] / 1000})
            s_new = self._rk4(s, F, pitch_rad, m_t * 1000.0, cd_fn, aref, True)
            fuel = max(0.0, fuel - mdot * DT)
            t += DT
            if s_new[0] <= R:
                # interpolate touchdown
                f = (s[0] - R) / max(1e-9, s[0] - s_new[0])
                st_ = tuple(s[i] + f * (s_new[i] - s[i]) for i in range(4))
                vs = math.hypot(st_[2], st_[3] - self.v_rot)
                dr = st_[1] * R
                res.touchdown_ms, res.downrange_m, res.pad_error_m = vs, dr, abs(dr)
                zone = "RTLS" if abs(dr) <= 1500.0 else ("ASDS" if 20_000.0 <= dr <= 680_000.0 else None)
                if vs <= 3.5 and zone:
                    res.outcome, res.diagnostic = "success", f"{zone} touchdown {vs:.2f} m/s, downrange {dr/1000:.1f} km"
                elif vs <= 3.5:
                    res.outcome, res.diagnostic = "off_zone", f"soft touchdown {vs:.2f} m/s outside zones (downrange {dr/1000:.1f} km)"
                else:
                    res.outcome, res.diagnostic = "crash", f"hard touchdown {vs:.1f} m/s, downrange {dr/1000:.1f} km"
                s = st_
                break
            s = s_new
        res.flight_time_s = t - t0
        res.propellant_remaining_t = fuel
        return res
