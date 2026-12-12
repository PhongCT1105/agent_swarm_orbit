# Flight ops: first mission and findings (Starbound, ticks 589–830)

We reached orbit twice and sold $77k of beamed solar power, but lost every craft to wear, overheating and debris. Cash went from $3.98M to $3.13M by tick 792. All figures are in-game dollars.

## What we learned

**Building**
- One `solar_power_transmitter` per satellite (420 kW) can be built on Earth. Two or more (840 kW+) need an orbital shipyard and off-Earth materials. A 480 kW design was still classed as Earth-buildable, so the limit is between 480 and 840 kW.
- `design_parametric_vehicle` is free. Our 650 t + 220 t "Heavy-A" cost $308k to build at Vandenberg.

**Launching**
- Earth launches can't go straight to `meo_ring`. The server requires a low parking orbit first.
- From Vandenberg, azimuth 189.26° reaches `sso_polar` with no plane change.
- Our Lambert search puts `leo_return` to `meo_ring` at about 5.5 km/s. This is our estimate, not yet confirmed by the server.
- The local simulator predicted 48.2 t of fuel left; the official stand gave 47.9 t.

**Earning**
- Two satellites in `sso_polar` earned about $2,700 per tick at full health. Income fell in line with health.

**Surviving**
- Everything we had in `sso_polar` lost about 2% health per tick, even with no solar storm active. At that rate a satellite lasts about 50 ticks, so it cannot repay its cost. Heavy debris is the likely cause, but this is unconfirmed.
- `evade_conjunction` worked: no dodged pass caused damage. It does not stop the wear.
- The official `kessler_debris` test did not show this wear. Passing it does not mean a satellite will last.
- `repair_assembly` in orbit needs a fabricator, shipyard core or rover at the same node, plus structural parts **and avionics**. One 25% repair used 0.78 t parts and 0.15 t avionics.
- Scrapping a spent Heavy-A stage gave 20.2 t metals and 13.4 t structural parts, but no avionics.
- Craft with no working controller get hit. Dead craft shatter and add debris.

## Mistakes to avoid
1. We chose the orbit before measuring wear there.
2. The repair craft had no radiator and overheated.
3. We carried no avionics, so the second repair failed.

## Open issues
- **Cash is draining with no craft in orbit**: about $230 per tick over ticks 835–917. Earlier account data showed $22k in state-snapshot fees, so something using the team token is probably still polling `/v1/company/telemetry` or `/state`. Find it and stop it.
- What causes the 2% wear, and does it happen in cleaner orbits?
- What is the cheapest way to reach `meo_ring`, which had about 4% collision risk?

## What's here
| Path | Contents |
|---|---|
| `ground/sim.py` | Local ascent simulator |
| `ground/check_sim.py` | Compares the simulator with the official test, offline |
| `ground/size.py`, `tune_heavy.py`, `opt.py` | Rocket sizing and autopilot tuning |
| `ground/lambert.py` | Transfer search; needs `/v1/catalog` saved as `data/catalog.json` |
| `ground/ingest.py`, `api.py` | Free stream recorder and API client |
| `flight_sw/` | Autopilots that reached orbit, and satellite controllers |
| `missions/` | Archived live orders. **These spend in-game cash**, so they need `--live` |
| `results/` | Official test results, plus health, income and event logs |

Run everything from `flight-ops/`, for example `python3 ground/check_sim.py`. Live scripts read `SPACERACE_API_TOKEN` from `flight-ops/.env`, which is git-ignored.
