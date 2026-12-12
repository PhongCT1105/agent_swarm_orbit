def step_site(telem, mem):
    cmd = {"enabled": True, "duty_cycle": 1.0, "priority": 1, "heater_kw": 0.0, "cryocooler_kw": 0.0, "coolant_loop": "dual",
           "edac_scrub": telem["edac_seu_count"] > 0, "gimbal_dither": True, "evade_conjunction": telem["collision_risk_pct"] > 1.2,
           "auto_repair": telem["health"] < 0.95 and telem["repair_parts_needed_t"] > 0.0}
    if telem["sel_latched"]:
        cmd["avionics_power_cycle"] = True
        cmd["duty_cycle"] = 0.0
        return cmd
    t = telem["bus_temp_k"]
    if telem["flare_active"]:
        cmd["duty_cycle"] = 0.5
    if telem["battery_pct"] < 0.15:
        cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.3)
    if t < 248.0:
        cmd["heater_kw"] = clamp((252.0 - t) * 3.5, 5.0, 40.0)
        cmd["coolant_loop"] = "stowed"
    elif t > 338.0:
        cmd["duty_cycle"] = min(cmd["duty_cycle"], clamp((362.0 - t) / 24.0, 0.0, 1.0))
    return cmd
