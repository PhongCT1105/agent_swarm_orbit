"""Catalog-based orbital workbench. Positions in km, velocities in km/s."""

from math import (
    acos,
    asin,
    cos,
    cosh,
    degrees,
    dist,
    pi,
    radians,
    sin,
    sinh,
    sqrt,
    hypot,
)

MU = {
    "earth": 398600.4418,
    "moon": 4904.8695,
    "sun": 1.32712440018e11,
    "mars": 42828.37,
    "jupiter": 126686534.0,
}


def bearings(port, inc):
    q = cos(radians(inc)) / cos(radians(port["lat_deg"]))
    if abs(q) > 1:
        return []
    a = degrees(asin(q))
    lo, hi = port["min_azimuth_deg"], port["max_azimuth_deg"]
    return sorted({b for b in (a, a % 360, 180 - a, (180 - a) % 360) if lo <= b <= hi})


def state(o, hours):
    a = o["a"] * (149597870.7 if o["parent"] == "sun" else 1)
    e = o["e"]
    n = 2 * pi / o["period_hours"]
    m = (radians(o["mean_anomaly_0_deg"]) + hours * n) % (2 * pi)
    E = m
    for _ in range(25):
        step = (E - e * sin(E) - m) / (1 - e * cos(E))
        E -= step
        if abs(step) < 1e-12:
            break
    else:
        raise ValueError("Kepler iteration failed")
    i, w, l = [radians(o[k + "_deg"]) for k in ("inc", "arg_periapsis", "lon_asc_node")]

    def rotate(x, y):
        u = x * cos(w) - y * sin(w)
        v = x * sin(w) + y * cos(w)
        return (
            u * cos(l) - v * cos(i) * sin(l),
            u * sin(l) + v * cos(i) * cos(l),
            v * sin(i),
        )

    b = a * sqrt(1 - e * e)
    rate = n / 3600 / (1 - e * cos(E))
    return rotate(a * (cos(E) - e), b * sin(E)), rotate(
        -a * sin(E) * rate, b * cos(E) * rate
    )


def lambert(p, q, seconds, mu, long_way=False):
    """Universal variables, zero revolutions."""
    r, s = hypot(*p), hypot(*q)
    c = sum(x * y for x, y in zip(p, q)) / (r * s)
    if abs(c) >= 1 - 1e-12 or seconds <= 0:
        raise ValueError("Degenerate transfer")
    A = (-1 if long_way else 1) * sqrt(r * s * (1 + c))
    lo, hi = -4 * pi * pi, 4 * pi * pi
    for _ in range(80):
        z = (lo + hi) / 2
        u = sqrt(abs(z))
        if abs(z) < 1e-6:
            C, S = 0.5 - z / 24, 1 / 6 - z / 120
        elif z > 0:
            C, S = (1 - cos(u)) / z, (u - sin(u)) / u**3
        else:
            C, S = (cosh(u) - 1) / (-z), (sinh(u) - u) / u**3
        if C <= 0:
            break
        y = r + s + A * (z * S - 1) / sqrt(C)
        if y <= 0:
            lo = z
            continue
        dt = ((y / C) ** 1.5 * S + A * sqrt(y)) / sqrt(mu)
        if abs(dt - seconds) < 1e-7 * seconds:
            g = A * sqrt(y / mu)
            return (
                tuple((b - (1 - y / r) * a) / g for a, b in zip(p, q)),
                tuple(((1 - y / s) * b - a) / g for a, b in zip(p, q)),
            )
        if dt < seconds:
            lo = z
        else:
            hi = z
    raise ValueError("No converged transfer")


def windows(origin, dest, departures, durations, parking=(None, None)):
    """Each optional parking tuple is (local mu, parking radius km)."""
    if origin["parent"] != dest["parent"]:
        raise ValueError("Supply elements in a shared frame")
    mu = MU[origin["parent"]]
    results = []
    for t in departures:
        p, v = state(origin, t)
        for h in durations:
            if not 1 <= h <= 200000:
                continue
            q, w = state(dest, t + h)
            for long_way in (False, True):
                try:
                    a, b = lambert(p, q, h * 3600, mu, long_way)
                except ValueError:
                    continue
                cost = 0
                for dv, park in zip((dist(a, v), dist(b, w)), parking):
                    if park:
                        vc = sqrt(park[0] / park[1])
                        dv = sqrt(dv * dv + 2 * vc * vc) - vc
                    cost += dv
                results.append(
                    dict(depart_hours=t, tof_hours=h, long_way=long_way, dv_kms=cost)
                )
    return sorted(results, key=lambda x: x["dv_kms"])


if __name__ == "__main__":
    import json
    from pathlib import Path

    c = json.loads(Path(".spacerace/catalog.json").read_text())
    nodes = {x["id"]: x.get("orbital_elements") for x in c["nodes"]}
    print(
        windows(
            nodes["leo_return"],
            nodes["geo_ring"],
            [c["sim_hours"] + 8.64 * i for i in range(10)],
            range(2, 14),
        )[:3]
    )
