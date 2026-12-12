import math

# Booster recovery GNC (Space Race onboard VM subset).
# 1) retrograde coast, 2) 3-engine entry burn to cap dynamic pressure,
# 3) aerodynamic braking, 4) late single-engine landing burn (hoverslam)
# with throttle = required deceleration / available deceleration.
# Explicit retrograde pitch: the server holds +90 deg if pitch_deg is omitted.

def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    vh = telem["v_rel_tangential_ms"]
    vs = telem["v_surface_ms"]
    g = telem["local_g_ms2"]
    mass = telem["mass_t"] * 1000.0
    n = telem["engine_count"]
    fmax = telem["max_thrust_kn"] * 1000.0
    cmd = {"throttle": 0.0, "pitch_deg": 90.0}
    if vs < 0.3 and alt < 2.0:
        return cmd
    cmd["pitch_deg"] = degrees(atan2(-vr, -vh))

    # entry burn
    if vr < 0.0 and alt < 65000.0 and alt > 18000.0 and (vs > 780.0 or telem["dyn_pressure_pa"] > 50000.0):
        cmd["throttle"] = 1.0
        cmd["active_engines"] = 3 if n >= 3 else n
        return cmd
    if vr >= 0.0 or alt > 25000.0:
        return cmd

    a1 = fmax / n / mass
    h = max(0.5, alt - 1.0)
    a_req = (vs * vs - 0.64) / (2.0 * h) + g * (-vr / max(vs, 0.1))
    n3 = 3 if n >= 3 else n
    if mem.get("lb", False) == False:
        # let drag brake to near-terminal speed; light one engine late,
        # three only if one cannot stop us in time
        if a_req >= 0.85 * a1 * n3:
            mem["lb"] = True
        elif alt < 8000.0 and a_req >= 0.85 * a1:
            mem["lb"] = True
        else:
            return cmd
    ne = 1 if a_req <= 0.95 * a1 else n3
    a_eng = a1 * ne
    thr = a_req / a_eng
    if thr < 0.32:
        thr = 0.32 if (vs > 1.5 or alt > 3.0) else 0.0
    cmd["throttle"] = clamp(thr, 0.0, 1.0)
    cmd["active_engines"] = ne
    if vs < 10.0:
        cmd["pitch_deg"] = clamp(90.0 + clamp(vh * 3.0, -20.0, 20.0), 70.0, 110.0)
    return cmd
