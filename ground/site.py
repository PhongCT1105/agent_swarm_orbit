def step_site(telem, mem):
    temp = telem["bus_temp_k"]
    spare = max(
        0, telem["solar_gen_kw"] + telem["nuclear_gen_kw"] - telem["base_draw_kw"]
    )
    heat = min(150, spare, max(0, (245 - temp) * 2))
    cryo = 0
    if telem["fuel_lh2_t"] > 0 and temp < 340:
        cryo = min(120, (spare - heat) * 0.4)
    duty = min(1, (spare - heat - cryo) / max(0.01, telem["full_duty_draw_kw"]))
    if (
        temp > 345
        or temp < 238
        or telem["flare_active"]
        or telem["has_active_fault"]
        or telem["sel_latched"]
    ):
        duty = 0
    return {
        "duty_cycle": duty,
        "coolant_loop": 3 if temp > 310 else 1,
        "heater_kw": heat,
        "cryocooler_kw": cryo,
        "edac_scrub": True,
        "avionics_power_cycle": telem["sel_latched"],
    }
