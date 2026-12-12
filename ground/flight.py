import math


def step(telem, mem):
    phase = telem["phase"]
    if phase == "orbital_docking":
        x = telem["rel_x_m"]
        y = telem["rel_y_m"]
        vx = telem["rel_vx_ms"]
        vy = telem["rel_vy_ms"]
        n = telem["mean_motion_rad_s"]
        cap = max(0.0001, telem["max_rcs_accel_ms2"])
        ax = -3 * n * n * x - 2 * n * vy - 0.004 * x - 0.13 * vx
        ay = 2 * n * vx - 0.004 * y - 0.13 * vy
        return {
            "thrust_x": max(-1, min(1, ax / cap)),
            "thrust_y": max(-1, min(1, ay / cap)),
        }
    if phase == "atmospheric_reentry":
        return {
            "aoa_cmd_deg": min(30, telem["heat_flux_wm2"] / 8000),
            "bank_deg": 0,
            "throttle": 0,
        }
    vr = telem["v_radial_ms"]
    h = telem["alt_m"]
    accel = telem["max_thrust_kn"] / max(0.001, telem["mass_t"])
    if phase == "ascent":
        mu = telem["body_mu_m3_s2"]
        r = telem["r_m"]
        R = telem["body_radius_m"]
        vt = telem["v_tangential_ms"]
        energy = 0.5 * (vr * vr + vt * vt) - mu / r
        target = max(145000, telem["target_alt_m"])
        if energy < 0:
            a = -mu / (2 * energy)
            e = math.sqrt(max(0, 1 + 2 * energy * (r * vt) ** 2 / (mu * mu)))
            if a * (1 - e) - R >= 145000 and e < 0.22 and a * (1 + e) - R < 4 * target:
                return {"throttle": 0.0, "pitch_deg": 0.0}
        pitch = 90 - min(85, max(0, (telem["t"] - 10) * 0.42))
        if h > 80000:
            wanted = min(900, (target - h) / 250)
            pitch = math.degrees(
                math.asin(
                    max(
                        -0.8,
                        min(
                            0.9,
                            (telem["local_g_ms2"] - vt * vt / r + (wanted - vr) / 45)
                            / max(0.01, accel),
                        ),
                    )
                )
            )
        q = telem["dyn_pressure_pa"]
        power = max(
            0.32,
            min(1, 0.78 * telem["max_q_limit_pa"] / max(1, q), 110 / max(1, accel)),
        )
        return {
            "pitch_deg": pitch,
            "throttle": power,
            "stage_sep": telem["stage_fuel_t"] < 0.01,
        }
    g = telem["local_g_ms2"]
    vx = telem["v_rel_tangential_ms"]
    braking = max(0.01, accel - g)
    desired = -math.sqrt(2 * braking * max(0, h) * 0.6 + 1)
    up = max(0, g + (desired - vr) / 2)
    side = -vx / 3
    power = min(1, math.hypot(up, side) / max(0.01, accel))
    cmd = {
        "pitch_deg": math.degrees(math.atan2(up, side)),
        "throttle": max(0.32, power) if power > 0.15 else 0,
    }
    if phase == "powered_descent":
        cmd["anchor_grapple"] = g < 0.05 and h < 40
    return cmd
