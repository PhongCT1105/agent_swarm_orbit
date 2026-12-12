# Mission physics & operations gaps (audit, t≈3190)

Sources: data/docs/skill.md (SKILL.md v18.3, the only data/docs file with real content; physics/actions/protocol/flight-vm .md are SPA HTML shells), tests/fixtures/schema_v18.json, scratchpad catalog, live DB `data/spacey.sqlite3` (co-38349) and `data/groundseg.sqlite3` (another company, Starbound: same server, 983 receipts incl. 6 LEO→MEO transfers).

## Top: items that blocked or endangered the first MEO mission

| Rule | Source | Status | Risk | Fix |
|---|---|---|---|---|
| Surface launches only reach a LOW parking shell. `earth_* -> meo_ring` is rejected | live receipt t3110; skill §4.2 "must insert into low parking orbit first" | **FIXED** in launch.py: it launches to the cheapest low shell, and followups[0] is the onward `launch_transit` with `tof_hours` and the same `kits` | Rejected launch ($0) | done + tests |
| Ascent program must be bound (`bind_flight_software`, phase ascent) before `launch_transit`; there is no autopilot | skill §2; every Starbound launch has a "bound Ascent GNC" receipt | asm-38830 had `flight_programs={}` at t2994. Planner never checked this | Launch fails | **FIXED**: a problem plus `prerequisites` (Engineering owns the bind) |
| Onward Δv (Earth orbit → Earth orbit) = Hohmann + one combined plane change at the high orbit, using inc **and RAAN** | reproduces the server's 5092 m/s for leo_return→meo_ring exactly | encoded in `missionops.earth_transfer_dv_ms` | — | done |
| Server propellant rule: `prop = (dry_after_ascent + payload) × (exp(dv/(Isp·g0)) − 1)` | matches Lambert receipt (19.97 t) and plane-change receipts (23.03 t, 11.02 t) | encoded | K3+G1 needs ~64 t after ascent for MEO; the stand left 33.9 t with S2 attached → ~30 t short | Planner flags it (`residual_fuel_t`). Options: top up at the parking node, an ascent program that drops S2 early (still ~3 t short), or a SunTug (sat with its own kick stage) |
| A kit with no propulsion deployed short of its destination can never move | SunSat-G1 has no stages | live org deployed G1 at leo_return (t3187) | Revenue at 0.62 coupling, LEO wear | Planner WARNING note |
| Booster recovery needs a bound `booster_landing` program | skill §4.1.4 | none uploaded | S1 expended, no −62% reuse | note in planner |
| Propellant split per stage, stoichiometric | skill §4.2; Starbound ratio-violation receipt | planner OK (`propellant_requirements`) | — | — |

## Other rules and their status

| Rule | Source | Status / risk | Fix |
|---|---|---|---|
| Azimuth must lie inside the spaceport corridor; `cos i = cos lat · sin az` | skill §3.4 | OK (`astro/launch.py`). Wallops→leo_return az 51.80°, no plane change | — |
| Weather `scrub` aborts on the pad unless `weather_override` | skill §3.3 | OK (planner holds) | — |
| LEO-shell launches arrive at the shell 1 tick after ORBIT ACHIEVED. The plane change is burned from residual fuel | Starbound receipts/events | OK | — |
| `deploy_kit` unpacks at the current node. Then off-Earth assets need `bind_site_autonomy` | schema; skill §6 | Ops does this by hand | post_launch_plan tool not built (time-boxed) |
| Beamed power needs no `power_beam_target_node` (Starbound's sats earned with policy defaults) | Starbound snapshot | OK | — |
| Thermal bus model (louver, T⁴, MLI); envelope 218/238/345/395 K | skill §4.3 | `thermal_power_check` built. SunSat-G1 ≈280 K at meo, nominal to ~23% health (model) | Repair well above 30% health: measured runaway at ~0.25 |
| Wear: sso_polar 2.5%/tick, leo_freeflyer ~0.16%/tick, meo_ring ~0.04%/tick | Starbound telemetry | leo_return not measured | Measure our G1 at leo_return with asset_metrics |
| Off-Earth repair needs a co-located Fabricator/ShipyardCore/FrameMobile, +0.78 t structural_parts + 0.15 t avionics per +25%. Not possible at ≤5% health | receipts | no repair asset at leo_return | Plan a RepairBot-R, or scrap the spent K3 there for parts |
| Spent stages are live, unpowered hulls and get debris hits (sso_polar) | skill §4.3; impact events | K3 at leo_return | `scrap_assembly` it (yields metals + structural_parts at the node) |
| Comms: ±118° dish cone; off-pass commands queue (`command_queued`), step_site keeps running | skill §5 | Agents must not resend queued commands | — |
| `thermal_reflex` (runner.py) sets duty at >340/370 K, but a bound step_site sets its own duty every tick and can override it | runner.py, sunsat-fdir-v1 | possible fight | Keep FDIR thresholds consistent (they are: 345/365/385) |
| `read_docs` physics/flight-vm/actions return HTML shells | data/docs | agents learned to use `skill` | fetch `/SKILL.md` sections instead |
