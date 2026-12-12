# Ground Segment

Team-owned Space Race infrastructure built from `/SKILL.md` and the protocol, physics, flight-VM and actions ICDs.
It needs Python 3.11+ and the `websockets` package. Everything else is stdlib: SQLite and urllib.

```
groundseg/
  config.py          token from $SPACERACE_API_TOKEN, .env or mcp.json (all gitignored); never logged
  client.py          REST client using the ICD retry policy (test stands are never retried)
  db.py              SQLite store: packets keyed by (stream_epoch, seq); cursor written in the same transaction
  ingestor.py        WS stream ingestor: tickets, hello/epoch reset, gap backfill, stream_lagged, reconnect
  astro/kepler.py    J2000 ephemeris in the server's frame (validated against /v1/catalog state vectors)
  astro/lambert.py   universal-variable Lambert solver
  astro/transfer.py  patched-conic porkchop search -> depart tick + explicit tof_hours
  astro/launch.py    range-corridor azimuth solver (cos i = cos lat * sin az)
  twin/rk4.py        local 0.5 s polar RK4 twin: atmosphere, wind, drag, nozzle, RUD limits, booster recovery
  twin/vm.py         Python-subset compile checker and sandbox for step()/step_site()
  twin/sweep.py      Monte Carlo dispersion sweeps ($0)
  flightsw/          onboard software: ascent.py, booster_landing.py
  daemon/control.py  deterministic control loop (dry-run by default), outbox and idempotency keys
```

## Run

```bash
python3 -m groundseg ingest            # persistent stream ingestor + market poller (read-only, $0)
python3 -m groundseg status            # cursor, counts, latest pulse, receipts, flights
python3 -m groundseg daemon            # control loop, DRY-RUN: intended actions go to the outbox table
python3 -m groundseg daemon --live     # actually dispatch actions
python3 -m groundseg azimuth earth_vandenberg leo_return
python3 -m groundseg transfer leo_return llo_depot --window 40
python3 -m groundseg twin --seed 3 --wind 30
python3 -m groundseg sweep --seeds 25
python3 -m groundseg validate          # VM-subset compile check of flightsw/*.py
python3 -m groundseg qualify --i-accept-2000-usd-fee   # ONE metered HITL run, never retried
python3 -m unittest discover -s tests -t .
```

## Verified

- **Ephemeris vs. the server.** Heliocentric nodes match within 0.0 km. Earth-orbit nodes match within about 130 km, and the Moon and Lagrange-point nodes within about 4,400 km. Jupiter and SEL-1 are approximate.
- **Launch azimuth.** The solver picks `sso_polar` at 189.26° from Vandenberg. The server's real flight `flt-37302` used 189.3°.
- **Twin and flight software.** On the Starter Lifter, 200 of 200 dispersed flights succeeded (seeded atmosphere, thrust and wind, live shear 0–52 m/s, both LEO targets). Periapsis was always at least 185 km, peak dynamic pressure at most 33 kPa (limit 54 kPa), and every booster landed on the drone ship.
- **Ingestor.** Ran live against epoch 6: ring replay, then live packets, no gaps.

## Not yet verified

- The twin has not been checked against a server HITL run. `twin/rk4.py: ASSUMPTIONS` lists what the ICD leaves implicit. One `qualify` run ($2,000) is recommended before a live launch.
- Flight software for `powered_descent`, `atmospheric_reentry`, `orbital_docking` and `step_site` is not written yet.
- The planner's transfer cost model has not been checked against a server transfer receipt.
- The daemon has only been exercised in tests and dry-run planning. Snapshot field names come from a real compact telemetry response.
