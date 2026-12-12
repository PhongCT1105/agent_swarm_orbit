"""Approximate Earth ascent and thermal test benches. SI except tonnes and kN."""

from math import sin, cos, exp, sqrt, hypot, pi, radians, log
from .flight import step

R = 6371000.0
MU = 3.986004418e14


def rk4(fn, y, dt=0.5):
    def offset(k, f):
        return [a + dt * f * b for a, b in zip(y, k)]

    a = fn(y)
    b = fn(offset(a, 0.5))
    c = fn(offset(b, 0.5))
    d = fn(offset(c, 1))
    return [
        v + dt * (w + 2 * x + 2 * z + t) / 6 for v, w, x, z, t in zip(y, a, b, c, d)
    ]


def ascent(
    stages,
    payload,
    rotation=400,
    target=400000,
    wind=0,
    density=1,
    thrust=1,
    elevation=0,
    controller=step,
):
    """Stages ordered bottom first: dry t, fuel t, vacuum kN, base Isp s, epsilon."""
    mem = {}
    j = 0
    y = [R, 0, 0, rotation, stages[0][1]]
    for k in range(3600):
        dry, fuel, F, isp, eps = stages[j]
        dead = payload + dry + sum(s[0] + s[1] for s in stages[j + 1 :])

        def environment(state):
            r, _, vr, vt, m = state
            h = max(0, r - R) + elevation
            f = (
                density
                * exp(-h / (8400 * (1.04 if h < 12000 else 0.9)))
                * max(0, min(1, (110000 - h) / 6000))
            )
            shear = (
                wind
                * (0.32 + 0.68 * exp(-0.5 * ((h - 11500) / 4200) ** 2))
                * max(0, min(1, (110000 - h) / 35000))
            )
            u = vt - rotation * r / R - shear
            speed = hypot(vr, u)
            q = 0.5 * 1.225 * f * speed**2
            mach = speed / sqrt(401.8 * (288 - 0.0055 * min(h, 12000)))
            cd = 0.17 + 0.28 * exp(-(((mach - 1.05) / 0.32) ** 2))
            if mach > 1.25:
                cd += 0.13 / sqrt(max(0.3, mach**2 - 0.85))
            eta = 1 - min(0.72, f * (0.045 + 0.0072 * eps))
            return (
                u,
                q,
                q * cd * pi * 4 / 1000 / max(0.001, speed),
                F * eta * thrust,
                isp * (0.91 + 0.13 * log(eps / 8) / log(15)) * eta,
            )

        r, theta, vr, vt, m = y
        u, q, drag, force, eff = environment(y)
        t = dict(
            phase="ascent",
            t=k * 0.5,
            r_m=r,
            alt_m=r - R,
            body_radius_m=R,
            body_mu_m3_s2=MU,
            v_radial_ms=vr,
            v_tangential_ms=vt,
            local_g_ms2=MU / r**2,
            stage_fuel_t=m,
            mass_t=dead + m,
            max_thrust_kn=force,
            target_alt_m=target,
            dyn_pressure_pa=q,
            max_q_limit_pa=52000,
        )
        cmd = controller(t, mem)
        yield t, cmd
        if q > 52000 or r < R or cmd["throttle"] == 0:
            return
        if cmd.get("stage_sep") or m <= 0:
            j += 1
            if j == len(stages):
                return
            y[4] = stages[j][1]
            continue
        angle = radians(cmd["pitch_deg"])

        def derivative(state):
            r, _, vr, vt, mass = state
            u, q, d, Fmax, I = environment(state)
            burn = min(Fmax * cmd["throttle"], 2 * m * 9.80665 * I)
            return [
                vr,
                vt / r - rotation / R,
                (burn * sin(angle) - d * vr) / (dead + mass) - MU / r**2 + vt * vt / r,
                (burn * cos(angle) - d * u) / (dead + mass) - vr * vt / r,
                -burn / (9.80665 * I),
            ]

        y = rk4(derivative, y)
        y[4] = max(0, y[4])


def thermal(temp, sink, env, mass, capacity_kwh_k, radiator_kw, heat_kw, cryo_kw):
    for _ in range(8):
        rad = (
            radiator_kw
            * max(0.045, min(1, (temp - 268) / 18))
            * (temp**4 - sink**4)
            / 9.19e9
        )
        leak = (0.011 + 0.00075 * mass) * (temp - env)
        temp += (heat_kw + 1.15 * cryo_kw - rad - leak) * 1.08 / capacity_kwh_k
    return temp


def cooling_kw(hot, boil, leak_kw):
    return leak_kw / max(0.005, min(1.2, 0.28 * boil / max(15, hot - boil)))
