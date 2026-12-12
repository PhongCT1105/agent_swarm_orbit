import math

# Ascent GNC for two-stage launchers (Space Race onboard VM subset).
# Gravity turn through the atmosphere, closed-loop radial-acceleration
# guidance to a circular orbit, explicit SECO.  Raw sensors only.

def orbit(telem):
    mu = telem["body_mu_m3_s2"]
    r = telem["r_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    R = telem["body_radius_m"]
    en = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    e = sqrt(max(0.0, 1.0 + 2.0 * en * h * h / (mu * mu)))
    if en >= 0.0:
        return [1.0e12, -R, e]
    a = -mu / (2.0 * en)
    return [a * (1.0 + e) - R, a * (1.0 - e) - R, e]


def step(telem, mem):
    t = telem["t"]
    alt = telem["alt_m"]
    r = telem["r_m"]
    mu = telem["body_mu_m3_s2"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    stage = telem.get("stage_idx", 0)
    fuel = telem["stage_fuel_t"]
    mass = telem["mass_t"]
    q = telem["dyn_pressure_pa"]
    qlim = telem["max_q_limit_pa"]
    target = clamp(telem.get("target_alt_m", 220000.0), 160000.0, 260000.0)
    if target < 200000.0:
        target = 200000.0
    atm_top = 110000.0
    cmd = {"throttle": 1.0, "pitch_deg": 90.0}

    if mem.get("seco", False):
        cmd["throttle"] = 0.0
        return cmd

    el = orbit(telem)
    apo = el[0]
    peri = el[1]

    # ---- staging: keep a reserve in Stage 1 for booster recovery --------
    if stage == 0:
        if mem.get("s1_full", None) == None:
            mem["s1_full"] = fuel
        reserve = mem["s1_full"] * 0.13
        if fuel <= reserve:
            cmd["stage_sep"] = True
            cmd["throttle"] = 0.0
            mem["sep_t"] = t
            return cmd

    if telem["fairing_attached"] and alt > atm_top + 5000.0:
        cmd["fairing_jettison"] = True

    # ---- atmospheric gravity turn ---------------------------------------
    vair_t = telem["v_rel_tangential_ms"]
    fpa = 90.0
    if telem["v_air_ms"] > 15.0:
        fpa = degrees(atan2(vr, vair_t))
    if stage == 0:
        if alt < 800.0 or telem["v_air_ms"] < 60.0:
            pitch = 90.0
        elif t < mem.get("kick_end", 1.0e9) or mem.get("kick_end", None) == None:
            if mem.get("kick_end", None) == None:
                mem["kick_end"] = t + 10.0
            pitch = 86.5
        else:
            pitch = fpa
        # throttle down through max-Q
        thr = 1.0
        if q > 0.80 * qlim:
            thr = clamp(1.0 - (q - 0.80 * qlim) / (0.15 * qlim), 0.55, 1.0)
        # g-limit
        if telem["g_load"] > 5.5:
            thr = min(thr, 0.8)
        cmd["throttle"] = thr
        cmd["pitch_deg"] = clamp(pitch, -10.0, 90.0)
        return cmd

    # ---- upper stage: closed-loop insertion -----------------------------
    if t - mem.get("sep_t", -100.0) < 3.0:
        cmd["throttle"] = 0.0
        cmd["pitch_deg"] = clamp(fpa, -10.0, 90.0)
        return cmd

    v_circ = sqrt(mu / r)
    v_circ_t = sqrt(mu / (telem["body_radius_m"] + target))
    # SECO with margin: periapsis well above the 145 km floor, or bail out
    # before apoapsis approaches the 4x target ceiling.
    if peri >= 185000.0 or (peri > atm_top + 45000.0 and apo > 2.5 * target):
        mem["seco"] = True
        cmd["throttle"] = 0.0
        return cmd

    a_max = telem["max_thrust_kn"] * 1000.0 / (mass * 1000.0)
    if a_max <= 0.0:
        cmd["throttle"] = 0.0
        return cmd
    # zero-effort-miss terminal guidance on the radial channel: arrive at the
    # target radius with v_r = 0 exactly when horizontal speed is circular.
    ve = telem["isp_eff_s"] * 9.80665
    dv_go = max(0.0, v_circ_t - vt)
    t_go = max(10.0, mass * ve / (telem["max_thrust_kn"]) * (1.0 - exp(-dv_go / ve)) / 1.0)
    zem = target - alt - vr * t_go
    a_r = 6.0 * zem / (t_go * t_go) + 2.0 * vr / t_go
    g_eff = mu / (r * r) - vt * vt / r
    s = clamp((a_r + g_eff) / a_max, -0.7, 0.95)
    pitch = degrees(asin(s))
    if t_go <= 12.0 and mem.get("p_hold", None) != None:
        pitch = mem["p_hold"]
    mem["p_hold"] = pitch
    if alt < atm_top and q > 1000.0:
        pitch = clamp(pitch, fpa - 15.0, fpa + 15.0)
    cmd["pitch_deg"] = clamp(pitch, -60.0, 90.0)
    # gentle finish near circular speed
    dv = v_circ_t - vt
    thr = 1.0
    if dv < 150.0:
        thr = clamp(dv / 150.0, 0.32, 1.0)
    cmd["throttle"] = thr
    return cmd
