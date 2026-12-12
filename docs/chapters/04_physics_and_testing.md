# 4. Physics, spacecraft and qualification

Space Race publishes its underlying models, making a deterministic engineering approach practical. The simulation models orbital mechanics, launch windows, power, thermal balance, communications, and an economic environment. Use the exact official equations rather than inventing simulation behavior.

## Orbital destinations

| Node | Altitude | Typical role |
|---|---:|---|
| `leo_equatorial` | 400 km | Equatorial operations and depots |
| `leo_return` | 400 km | Manufacturing and Earth return |
| `leo_freeflyer` | 560 km | Microgravity assembly |
| `sso_polar` | 620 km | Solar power and computing |
| `meo_ring` | 20,200 km | Relays and energy |
| `geo_ring` | 35,786 km | High-sunlight power infrastructure |

The world also includes lunar, Martian and asteroid destinations. Confirm reachability and available assets in the live catalog.

## Engineering models in the published documentation

- J2000 ephemerides and Keplerian propagation: celestial position.
- Lambert transfers and vis-viva: orbital navigation models.
- RK4 numerical integration: local physics simulation.
- Stefan–Boltzmann radiation: heat rejection.
- Carnot efficiency: cryogenic cooling constraints.
- Friis propagation: communication link behavior.
- Elastic demand: market responses to supply.

## Environmental risks and controls

Weather and launch holds; orbital eclipse and power shortages; lunar nights; solar flares and communication outages; orbital debris; cryogenic boiloff; thermal degradation; dust and mechanical failure. Site control should detect abnormal conditions, enter a safe operational mode, recover when permitted, and report evidence. Use the organizer's reference FDIR cookbook as a starting point.

## Testing pipeline

Prior research reported five flight phases, seven site qualification scenarios, a $2,000 simulated flight qualification charge, $750 site qualification charge, and a maximum of two concurrent server tests. The reported rate limit is 16 tests per 10 ticks; verify the latest limits in the official spec. Local tests have no simulated server fee.

1. Read the catalog and exact VM contract.
2. Use the published local testing and linting reference.
3. Generate candidate scripts, test them locally, and record reproducible results.
4. Use official server qualification for promising candidates within permitted limits.
5. Bind the approved software to the correct asset and track the confirmed outcome.

No local tests or official qualifications were performed for this guide. The actual SDK and reference implementations remain on the organizers' site and authorized match server.

Sources: [Physics](https://mntnview-hack.durableintel.com/docs/physics), [Flight VM](https://mntnview-hack.durableintel.com/docs/flight-vm), [Local testing](https://mntnview-hack.durableintel.com/cookbooks/local-rk4-hitl-pipeline), [Site autonomy](https://mntnview-hack.durableintel.com/cookbooks/site-autonomy-fdir).
