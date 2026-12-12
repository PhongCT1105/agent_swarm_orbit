def step(telem, mem):
    alt = telem["alt_m"]
    r = telem["r_m"]
    mu = telem["body_mu_m3_s2"]
    rb = telem["body_radius_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    q = telem["dyn_pressure_pa"]
    qmax = telem["max_q_limit_pa"]
    en = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    peri = -1.0e9
    ecc = 1.0
    if en < 0.0:
        ecc = sqrt(max(0.0, 1.0 + 2.0 * en * h * h / (mu * mu)))
        peri = -mu / (2.0 * en) * (1.0 - ecc) - rb
    if mem.get("seco", False) or (peri >= 150000.0 and ecc < 0.2):
        mem["seco"] = True
        return {"throttle": 0.0, "pitch_deg": 0.0}
    cmd = {"throttle": 1.0}
    if telem["stage_idx"] == 0:
        if telem["stage_fuel_t"] <= 0.5:
            cmd["stage_sep"] = True
        cmd["throttle"] = clamp(1.0 - (q / qmax - 0.62) * 4.0, 0.45, 1.0)
        va = telem["v_rel_tangential_ms"]
        if telem["v_air_ms"] < 74.3871:
            pit = 90.0
        else:
            prog = degrees(atan2(vr, va))
            want = 90.0 - 4.1239 * pow(max(0.0, alt) / 1000.0, 1.0706)
            want = max(want, 27.7254)
            lim = 25.0
            if q > 3000.0:
                lim = clamp(0.6 * degrees(0.27 * qmax / q), 1.5, 20.0)
            vf = telem["v_air_ms"]
            pit = clamp(want, prog - lim, prog + lim) if vf > 60.0 else want
        cmd["pitch_deg"] = clamp(pit, -90.0, 90.0)
        return cmd
    acc = telem["max_thrust_kn"] / telem["mass_t"]
    g_eff = mu / (r * r) - vt * vt / r
    tgt = 152796.4739
    tgo = max(20.0, (sqrt(mu / r) - vt) / acc)
    tau = max(30.0, min(tgo, 170.0))
    ar = (6.0 * (tgt - alt) - 4.0 * vr * tau) / (tau * tau) if tau > 45.0 else (tgt - alt) / 900.0 - vr / 15.0
    s = clamp((ar + g_eff) / acc, -0.6, 0.85)
    cmd["pitch_deg"] = degrees(asin(s))
    if telem["fairing_attached"] and alt > 112000.0:
        cmd["fairing_jettison"] = True
    return cmd
