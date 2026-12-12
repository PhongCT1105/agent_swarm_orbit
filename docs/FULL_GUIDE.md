# Space Race — Full English Technical Guide

Independent research and strategy playbook | December 12, 2026

This guide reconstructs the earlier English analysis. It is not the official SDK or a verbatim website archive. See the source index and verify live parameters before execution.

## Contents

- 1. Event and simulation overview
- 2. Scoring, business models and market economics
- 3. Autonomous swarm architecture
- 4. Physics, spacecraft and qualification
- 5. API, action families and data engineering
- 6. Official quickstart and reference implementations
- 7. ATLAS: proposed competitive strategy
- 8. Team execution, presentation and missing information

---

# 1. Event and simulation overview

The Systems of Intelligence / Swarm Engineering Hackathon is a one-day event at Microsoft Silicon Valley in Mountain View, California, co-hosted with Durable Intelligence and Anthropic. The challenge, Autonomous Space Program, uses a shared world called Space Race. The objective is to build an autonomous swarm that designs systems and operates a space enterprise, reaching meaningful milestones such as orbit, escape, safe return and sustained industry. The event page describes the winner as the swarm that gets furthest; detailed overall judging weights remain unconfirmed.

Think of the competition as Kerbal Space Program (flight and orbital mechanics), Factorio (industrial production), EVE Online (competitive economy) and autonomous agent infrastructure combined. These are explanatory analogies, not official descriptions.

## Event logistics

| Item | Detail |
|---|---|
| Date | Saturday, December 12, 2026 |
| Venue | Microsoft Silicon Valley, 1045 La Avenida St, Mountain View, CA |
| Attendance | Up to 200 builders, teams of up to five |
| Build window | 10:30 AM–3:00 PM PST (4.5 hours) |
| Finalists | Six teams; live demonstration and casted broadcast |
| Credits | $500 Anthropic, $500 Durable Intelligence, $200 Azure per team |
| Credentials | Event Discord: match server URL, enrollment passcode, team token and credits |

| PST | Activity |
|---|---|
| 9:30 AM | Check-in and team formation |
| 10:00 AM | Kickoff |
| 10:30 AM | Build and match start |
| 12:30 PM | Lunch |
| 3:00 PM | Submission closes; floor judging |
| 3:30 PM | Refreshments and finalist selection |
| 4:00 PM | Partner talks |
| 4:30 PM | Finalist demonstrations |
| 5:00 PM | Investor panel |
| 5:15 PM | Awards |
| 5:30 PM | Networking |

## Starting resources and time

| Parameter | Initial value |
|---|---|
| Cash | $4 million simulated USD |
| Credit line | $1 million; $2.5 million after first Earth orbit |
| Home infrastructure | One pad and 150 Mbps dish, one of 50 spaceports |
| Starter craft | Starter Lifter Mk-I, dry tanks and blank flight VM |
| Nominal LEO payload class | 13.5 tonnes |
| Clock | 1 tick per real second at normal speed; 8.64 simulated hours per tick |
| Stream history | 16 ticks retained server-side |
| Interface | REST actions plus WebSocket telemetry |
| Published API surface | 48 action types, 22 REST endpoints |

At 1×, a minute equals 21.6 simulated days; one hour equals 1,296 days (approximately 3.55 years); 4.5 hours equals 5,832 days (approximately 16 years). The last calculation assumes continuous clock operation. Check live event phase before using any remaining-time estimate. The development window is not necessarily the final scoring horizon.

All teams share the same world and compete for demand and resources. Earth is the main external supplier and buyer; off-Earth commercial infrastructure is player-created. Teams can specialize, trade and collaborate rather than individually building every capability.

Sources: [Event portal](https://mntnview-hack.durableintel.com/), [Simulation overview](https://mntnview-hack.durableintel.com/sim), [Quickstart](https://mntnview-hack.durableintel.com/quickstart).


---

# 2. Scoring, business models and market economics

## Net Economic Value (NEV)

The earlier technical research identified NEV as an in-game measure of company value, comprising cash, escrow, appraised infrastructure, spacecraft, reusable boosters, secondary pads and inventory, less debt. Operational off-Earth infrastructure reportedly receives a 1.10× appraisal factor, and infrastructure at or below 5% health a 0.05× factor. Verify the precise appraisal rules in the physics specification and live server. NEV is an important economic objective, but the official event emphasizes exploration and autonomy too. Do not assume NEV alone determines the winner.

Illustrative comparison (millions of simulated dollars):

| | Deep-space explorer | Orbital industry |
|---|---:|---:|
| Cash | 1 | 6 |
| Infrastructure | 1.5 | 4 |
| Fleet | 2 | 2 |
| Debt | -1 | -0.5 |
| Simplified NEV | 3.5 | 11.5 |

This is a hypothetical simplified appraisal, not actual standings. The point is to turn mission achievements into valuable sustainable operations rather than spending all capital on exploration.

## Earth export markets

The following nominal values were identified in the earlier research. Check live catalog, demand and settlement rules before making investment decisions.

| Market | Base price | Initial demand-capacity parameter reported earlier |
|---|---:|---:|
| Beamed solar power | $480/MWh | 115 |
| Orbital compute | $620/PFLOP-tick | 90 |
| Zero-gravity manufacturing (ZBLAN) | $175,000/t | 62 |
| Returned platinum-group metals | $105,000/t | 135 |

### Orbital computing

A nominal compute module was reported to produce 4.5 PFLOPs with 180 kW power demand. At the base price, 4.5 × $620 = $2,790 per productive tick before constraints. Four modules need 720 kW at nominal operation and produce up to $11,160/tick at base price. They also require sufficient electrical generation, storage, thermal rejection, connectivity, health and deployment capability.

An illustrative forecast for four modules operating 5,000 productive ticks at 65% utilization and 30% price reduction:

- Gross revenue per tick = 4 × 4.5 × 620 × 0.65 × 0.70 = $5,077.80.
- Gross revenue over 5,000 ticks = $25,389,000.
- Assuming an entirely hypothetical $2 million initial investment, gross revenue less investment is $23,389,000, with simple payback about 394 productive ticks (6.6 real minutes at 1×).

These figures exclude deployment time, operating costs, maintenance, transport, financing, price changes, and potential throughput restrictions. They are arithmetic illustrations, not predicted actual performance or verified catalog costs.

### Beamed solar energy

Reported beaming coupling coefficients: LEO 0.62; MEO/SSO 0.88; GEO 1.00. Higher orbital efficiency must be compared with cost of transport, time to revenue and sunlight availability. The right metric is return on total deployed capital, not merely electrical efficiency.

### Manufacturing and mining

Orbital manufacturing requires feedstock, industrial power and heat management, production, storage, and return logistics to settle exports. Mining adds prospecting, extraction, refining, local energy supply and transport. These may be lucrative but are harder to establish during a short hackathon.

### Player-to-player commerce

Explore permitted business opportunities such as software and blueprint licensing, launch services, pads, communications, fuel, logistics, utilities and infrastructure access. Sealed RFP bids and multi-company agreements can support specialization. An infrastructure supplier can earn revenue from other teams' expansion, subject to actual demand, legal in-game contracts and successful delivery.

## Market saturation

Earlier research identified the following illustrative application of the documented elastic-demand function:

`P(Q) = P_base / (1 + 0.65 × Q / Q_cap)`

| Global supply / capacity | Price as % of base | Compute price at $620 base |
|---:|---:|---:|
| 0% | 100% | $620.00 |
| 50% | 75.47% | $467.92 |
| 100% | 60.61% | $375.76 |
| 200% | 43.48% | $269.57 |
| 300% | 33.90% | $210.17 |
| 500% | 23.53% | $145.88 |

Supply changes with other teams' decisions. Use the real market feed rather than assuming initial prices persist. The effective capacity parameters, settlement periods and units must be checked in the official specification.

## Credit

Prior research reported a 2% origination fee and per-tick interest of 0.00015 (0.015%). Illustrative simple interest over 100, 1,000, 3,600 and 16,200 ticks is 1.5%, 15%, 54% and 243%, respectively, excluding the origination fee. Actual accrual and debt settlement must be verified. Avoid carrying debt unnecessarily and maintain a reserve for operations.

Sources: [Physics specification](https://mntnview-hack.durableintel.com/docs/physics), [Actions and market reference](https://mntnview-hack.durableintel.com/docs/actions), [Simulation overview](https://mntnview-hack.durableintel.com/sim).


---

# 3. Autonomous swarm architecture

## Four official constraints

| Constraint | Required design response |
|---|---|
| Short telemetry history | Persist packets locally; recover gaps promptly |
| No server trajectory solver | Compute permitted navigation parameters locally using published physics |
| Blank flight/site VM | Supply, version, lint and qualify your own control software |
| Metered snapshots and communication delays | Run persistent ground control and independent onboard autonomy |

The portal directs teams to use hosted MCP for development and diagnostics, not a continuous interactive live-control loop. Live operations should run in the team's own service. The live environment is authoritative; local models are approximations.

## Three layers

```text
Strategic agents (Claude + Durable Intelligence; slow/event-driven)
       | investment proposals, plans, constraints
       v
Ground segment (persistent Python service; fast deterministic loop)
  WebSocket -> event store -> world state -> scheduler -> REST dispatcher
       ^                                    | confirmed receipts
       |                                    v
       +------------------- simulation server
                             |
                             v
       Onboard craft and site controllers (local VM)
```

### Strategic layer

Run strategic reasoning asynchronously, on meaningful state changes or approximately every 15–60 seconds as a starting design choice. Agents propose projects, diagnose failures, select market opportunities and revise plans. They should not block the ground loop or directly spend company cash without validation.

### Ground segment

Maintain a live view of the world, durable task state, local solvers and a deterministic executor. Track each action through submitted, accepted, queued, confirmed or failed states. Validate resource dependencies and reserve budgets. Use versioned state and bounded retries. Do not advance a workflow based on HTTP success alone.

### Onboard autonomy

Upload validated scripts for spacecraft and industrial assets, with local decisions based on raw telemetry. Design local operational safeguards to survive intermittent communications. Conceptual interfaces (verify actual VM syntax, sensor keys and returned commands in the official spec):

```python
def step(telem, mem):
    # Spacecraft VM entry point; implementation intentionally omitted.
    return commands

def step_site(telem, mem):
    # Industrial site VM entry point; implementation intentionally omitted.
    return commands
```

These are interface sketches, not runnable or qualified control programs.

## Durable intelligence and collective memory

Use durable workflows to preserve goals, constraints, commitments and task progress across worker/model restarts. Independently enforce numerical invariants such as nonnegative cash, remaining fuel, resource reservations and permitted actions in deterministic code. An experience archive should track hypothesis, input state/version, design hash, result, failure classification, applicability and evidence; do not confuse a model's confident statement with a verified outcome.

## Suggested technology stack

Python 3.11+, asyncio, HTTPX, WebSockets, SQLite WAL (or PostgreSQL when appropriate), Pydantic, NumPy/SciPy, OR-Tools, Docker/Azure, Pytest and a small read-only status API. Claude handles open-ended reasoning; use ordinary code for high-frequency data processing, arithmetic and validation. These are recommendations, not mandated libraries.

Sources: [Architecture](https://mntnview-hack.durableintel.com/docs/skill), [Hybrid swarm cookbook](https://mntnview-hack.durableintel.com/cookbooks/hybrid-swarm-architecture), [Simulation overview](https://mntnview-hack.durableintel.com/sim).


---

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


---

# 5. API, action families and data engineering

Use the authorized match server, not the documentation website, for API calls. Registration, authentication, action schemas and receipt semantics must come from the live API and official ICDs.

## Endpoint reference (selected endpoints, not all 22)

| Method and route | Role |
|---|---|
| `POST /v1/register` | Enroll company if no preallocated token is provided |
| `GET /v1/catalog` | Equipment, world and economic parameters |
| `GET /v1/event` | Match configuration |
| `GET /v1/health` | Server health |
| `GET /v1/company/whoami` | Company identity, financial state and cursor |
| `GET /v1/market/macro` | Global demand and economic information |
| `GET /v1/market/orderbook` | Market orders |
| `GET /v1/rfps` | Requests for proposals |
| `GET /v1/p2p/listings` | Service listings |
| `GET /v1/comms` | Public communications |
| `POST /v1/company/ws-ticket` | WebSocket access ticket |
| `WS /ws/company/stream` | Live stream |
| `GET /v1/company/stream` | Recover recent events |
| `POST /v1/company/actions` | Submit action batches |
| `GET /v1/openapi.json` | API definition |
| `GET /v1/schema` | Machine-readable schemas |

The earlier research identified the following breakdown of 48 actions:

| Domain | Count |
|---|---:|
| Vehicle and blueprint engineering | 3 |
| Flight and site software | 6 |
| Earth infrastructure and commands | 4 |
| Manufacturing, fueling and lifecycle | 10 |
| Navigation, prospecting and policy | 4 |
| Markets, credit and RFPs | 6 |
| P2P, utilities and communications | 15 |

## Selected action names

| Action | Purpose |
|---|---|
| `register_blueprint` | Register designs |
| `build_assembly` | Build assets |
| `deploy_kit` | Deploy infrastructure |
| `upload_flight_software` | Upload flight program |
| `bind_flight_software` | Assign program to spacecraft |
| `upload_site_autonomy` | Upload site program |
| `bind_site_autonomy` | Assign site program |
| `spot_trade` | Trade on Earth market |
| `refuel_assembly` | Refuel assets |
| `launch_transit` | Initiate transportation |
| `set_policy` | Set operating policies |
| `set_utility_tariff` | Set utility prices |
| `post_market_order` | Create market order |
| `submit_rfp_bid` | Bid on contract |
| `propose_p2p_contract` | Propose bilateral contract |
| `repair_assembly` | Maintain asset health |

Consult the official action reference for the entire set and exact request fields. This is a navigation aid rather than a complete schema.

## Reported resource limits (verify live)

| Resource | Limit per company |
|---|---:|
| Actions/batch and queued actions/tick | 64 each |
| Market orders | 32 |
| Assemblies | 512 |
| Payload kits | 60 |
| Blueprints | 80 |
| Flight programs | 48 |
| Site autonomy programs | 32 |
| Service listings | 24 |
| Bilateral proposals | 16 |
| Power subscriptions | 16 |
| WebSocket connections | 32 |

## Stream messages

The nine event families previously identified: `telemetry_pulse`, `action_receipt`, `command_queued`, `event`, `dm_received`, `order_fill`, `recon_geoscan`, `assay_discovery`, `flight_playback`. Use the current protocol for complete field definitions and connection lifecycle messages.

## Persistence and dispatch

Persist events using `(stream_epoch, seq)` as the deduplication key; store raw payloads alongside projected company state. Track stream cursor, gaps, ticket renewal, and recovery attempts. Snapshots do not necessarily contain historical flight playback, scans, DMs or receipts. Never fabricate a missing result. Mark the affected workflow uncertain and reconcile with authoritative data.

Suggested SQLite tables: `events`, `assets`, `telemetry`, `actions`, `receipts`, `market_prices`, `contracts`, `experiments`, `financials`, `plans`, `reservations`. Use transactional reservations and unique intent IDs to prevent conflicting spending or duplicate actions. Honor the server's documented idempotency mechanism. A successful HTTP response acknowledges a request, not necessarily successful in-game execution; wait for receipts and verify postconditions.

Sources: [Docs & API](https://mntnview-hack.durableintel.com/docs), [Protocol](https://mntnview-hack.durableintel.com/docs/protocol), [Actions](https://mntnview-hack.durableintel.com/docs/actions), [Stream cookbook](https://mntnview-hack.durableintel.com/cookbooks/stream-ingestor).


---

# 6. Official quickstart and reference implementations

## Set up development access

Install the required CLI tools, join the event Discord and obtain the match URL and authorized team token. If no token is supplied, one teammate registers using the official enrollment process. Never include credentials in Git, screenshots or logs.

The following uses placeholders and performs a read-only identity check after environment variables have been configured securely:

```bash
export SPACERACE_API_URL="https://YOUR_AUTHORIZED_MATCH_SERVER"
read -rs -p 'Team token: ' SPACERACE_API_TOKEN; echo
export SPACERACE_API_TOKEN
curl -fsS -H "Authorization: Bearer $SPACERACE_API_TOKEN" \
  "$SPACERACE_API_URL/v1/company/whoami" | jq .
```

For Claude Code development MCP, the official quickstart documents `claude mcp add --transport http spacerace` with the authorized `/mcp` URL and bearer header. Use `claude mcp list` to inspect the connection. Keep resulting local configuration private. Do not use the hosted MCP as the continuous live operations loop.

The official quickstart provides an SDK shell script at `/sdk/quickstart.sh` on the match server. Download and review the script before executing it according to organizer instructions. It is expected to produce the following official bundle:

```text
spacerace-docs/
  SKILL.md
  PROTOCOL_ICD.md
  ACTIONS_REF.md
  PHYSICS_SPEC.md
  FLIGHT_VM_SPEC.md
  openapi.json
  schema.json
```

These seven original files are not included here. This ZIP contains the independent guide and links, not the organizer's SDK or private documentation bundle.

## Six official cookbooks

| Cookbook | Contents | Organizer's approximate guide time |
|---|---|---:|
| [Stream ingestor](https://mntnview-hack.durableintel.com/cookbooks/stream-ingestor) | WebSocket, SQLite, authentication, recovery | 20 min |
| [Astrodynamics workbench](https://mntnview-hack.durableintel.com/cookbooks/astrodynamics-workbench) | Orbital models and navigation tools | 30 min |
| [Local RK4 testing](https://mntnview-hack.durableintel.com/cookbooks/local-rk4-hitl-pipeline) | Local physics, VM validation, qualification | 35 min |
| [Hybrid swarm architecture](https://mntnview-hack.durableintel.com/cookbooks/hybrid-swarm-architecture) | Durable orchestration and action dispatch | 30 min |
| [Site autonomy & FDIR](https://mntnview-hack.durableintel.com/cookbooks/site-autonomy-fdir) | Fault detection, isolation and recovery | 25 min |
| [Azure deployment](https://mntnview-hack.durableintel.com/cookbooks/azure-deployment-runbook) | Container deployment and persistent services | 20 min |

Reference guide times are not guaranteed implementation times. Read the official current code, adapt it to the live catalog, and test before use. No code from these cookbooks is copied into this guide.

Source: [First Orbit Quickstart](https://mntnview-hack.durableintel.com/quickstart), [Cookbook index](https://mntnview-hack.durableintel.com/cookbooks), [Resources](https://mntnview-hack.durableintel.com/resources).


---

# 7. ATLAS: proposed competitive strategy

ATLAS (Autonomous Space Economy Operating System) is our proposed architecture, not an organizer-provided product. The differentiator is a swarm that allocates capital intelligently, learns from verified experiments and runs infrastructure continuously. Instead of optimizing for the largest agent count, optimize meaningful milestone progress, resilience and risk-adjusted economic value.

## Strategy in one page

1. Build a reliable working baseline and demonstrate first orbit if feasible and aligned with judging.
2. Evaluate the earliest feasible revenue opportunities using real catalog values and demand.
3. Choose projects with a short path to positive cash flow; reserve liquidity for failures.
4. Reinvest only when marginal return remains attractive under competitive market conditions.
5. Operate equipment autonomously, with local safeguards and persistent workflows.
6. Expand mission scope and commerce when supported by capital and verified capability.

Alternative strategies such as Earth-based software licensing or trading may be valid and should not be dismissed simply because they do not require an immediate launch. Confirm judging priorities before choosing them as the main path.

## Business candidates (preliminary, not measured)

| Strategy | Revenue potential | Complexity | Risk |
|---|---|---|---|
| Orbital computing | Very high | Medium | Medium |
| Solar energy | Very high | Medium | Medium |
| Software licensing | Variable | Low–medium | Low |
| Communications infrastructure | Medium–high | Medium | Medium |
| Launch infrastructure | Medium | Low–medium | Low–medium |
| Fuel depots | High | High | Medium |
| Zero-gravity manufacturing | Very high | High | High |
| Lunar mining | High | Very high | High |
| Mars expansion | Uncertain | Very high | Very high |

These are qualitative hypotheses only. They should be reordered when costs, launch capacity, power balance, demand and remaining time become known. Computing may be saturated by other teams; energy may need substantial transport and equipment. Do not hard-code either as the winning strategy.

## Internal capital market

Have market, engineering and logistics agents independently submit structured projects. Each proposal includes dependencies, capital required, time to deployment, expected cash flow and NEV change, failure probabilities, salvage value, capacity, downside exposure and evidence references. A deterministic allocator selects a feasible portfolio rather than letting a manager LLM spend funds based on prose.

Proposed objective: maximize expected final NEV minus a risk penalty, subject to a cash reserve, verified asset availability, transport capacity, time, operational constraints and contractual obligations. Include a milestone component when the scoring rubric is known. Use a small enumerator or knapsack/constraint solver rather than an overly ambitious optimizer.

```text
Market / Engineering / Mission agents
                |
          Proposal pool
                |
  Feasibility + portfolio optimizer
                |
      Reserved budget + DAG tasks
                |
       Durable execution service
                |
      Telemetry + realized results
                |
       Verified experience archive
                +----> future proposals
```

## Six differentiated techniques

### Parallel candidate search

Ask workers to explore independent candidates with explicit assumptions. Evaluate them with permitted local models and official qualification results rather than LLM votes. Use beam search or numerical optimization only where the action space and evaluation cost justify it.

### Verified collective memory

Store successful designs and failed experiments keyed by input version, design hash, environmental conditions, evidence and result. Avoid repeating known failed candidates under identical conditions. A successful procedure is reusable only when its preconditions remain true.

### Dynamic worker allocation

Increase worker capacity around the current bottleneck (integration, engineering, economics or recovery). A bounded async priority queue is enough for an MVP. Do not build a distributed platform from scratch if it delays actual progress.

### Receding-horizon planning

Compute a short future plan, execute the next verified action, reconcile new state, and revise. If market prices fall or a prerequisite fails, stop committing to stale projects. Use deterministic numerical tools for repetitive calculations rather than paying LLM latency every tick.

### Economic compounding

Deploy productive capacity early; use profits to fund further capacity when it still has attractive marginal returns. Account for diminishing demand, deployment lead times, operating cost, failure and capital lockup. Compounding is a possibility, not guaranteed exponential growth.

### Adaptive market intelligence

Monitor macro demand, orders, public service listings and RFPs. Forecast marginal revenue at the supply level your next project would create. Consider specialization and permitted cooperation with other companies. Do not manipulate the service or access unauthorized data.

## Candidate prioritization

An illustrative heuristic is `(success_probability × expected_incremental_value − risk_penalty) / (time + weighted_cost + epsilon)`. Normalize units, ensure costs are not double-counted, and compare complete portfolios when projects share assets. Use conservative estimates until measured evidence becomes available.

## Evaluation

If authorized, compare a baseline single-agent or fixed-policy system with adaptive scheduling, search and verified memory. Track actual time to first milestone, NEV trajectory, realized revenue, deployment success, failed/duplicate action rate, recovery time, token cost, and asset uptime. Record the environment and time window for each run. Do not claim hypothetical ablation scores or benchmark results as measured data.

## Algorithms and priorities

| Method | Priority |
|---|---|
| Priority queues, dependency DAGs, state machines | Very high |
| Simple portfolio/linear optimization | High |
| Receding-horizon planning and beam search | High if useful |
| Constraint programming, numerical optimization | Conditional on problem |
| Evolutionary search and bandits | Optional |
| Monte Carlo tree search | Only with suitable fast rollouts |
| Training RL models or fine-tuning from scratch | Low given time budget |

The strategic goal is to convert successful engineering into sustainable autonomous operations, not just create an impressive agent architecture.


---

# 8. Team execution, presentation and missing information

## Suggested five-person team

| Role | Responsibilities |
|---|---|
| Systems architect | Ground service, scheduling, reliable execution, state |
| Simulation engineer | Physics, flight VM, qualification and integration |
| Economics engineer | Catalog, cost models, market intelligence and allocator |
| Autonomy engineer | Site controllers, FDIR, asset survival |
| Integration engineer | API, cloud, testing, contracts, demo |

## Suggested 4.5-hour plan (PST)

| Time | Outcome |
|---|---|
| 10:30–11:00 | Authenticate, persist stream, read catalog and build baseline; parallel technical work |
| 11:00–11:45 | Demonstrate working end-to-end operation and pursue first orbit |
| 11:45–12:30 | Launch a viable revenue project or pursue a validated alternate business |
| 12:30–13:15 | Integrate durable workflows and operational recovery |
| 13:15–14:00 | Scale the strongest project; respond to markets and bottlenecks |
| 14:00–14:30 | Evaluate actual results, resilience and constraints |
| 14:30–15:00 | Freeze changes, ensure stable autonomous operation, prepare submission |

These are stretch targets, not promises. A working small system beats a complex unfinished one. Keep a deployable baseline throughout.

## Missing live inputs

| Needed data | Where to obtain it |
|---|---|
| Match server URL and token | Organizer Discord |
| Exact equipment prices, masses, power, recipes, launch constraints | `/v1/catalog` |
| Clock, match phase and scoring horizon | `/v1/event` and organizers |
| Global supply and demand | `/v1/market/macro` |
| Prices, liquidity, services | `/v1/market/orderbook`, `/v1/p2p/listings` |
| Available contracts | `/v1/rfps` |
| Actual company state | `/v1/company/whoami` and authorized stream |
| Final judging weights and rules | Organizers |
| Original SDK, full schemas and reference implementations | Official quickstart / match server |

The most valuable next step is obtaining authorized catalog and event JSON. Build a project comparison with verified capex, payload mass, power, thermal needs, lead time, productive ticks, market capacity, maintenance, probability of failure and salvage value. Do not use the hypothetical example prices from this guide as actual equipment costs.

## Presentation

Demonstrate a concrete milestone, show how the persistent service made decisions and executed them, show actual logs and receipts, then show real economic and reliability metrics. Explain what is genuinely autonomous, how the system recovered from failures, and what was not completed. Keep the demo simple and reproducible.

## Master prompt for Claude Code (proposed)

> Read the official Space Race ICDs and six cookbooks in the workspace. Implement a persistent autonomous ground service in Python with asynchronous stream ingestion, SQLite WAL, typed API clients, receipt-based workflows, and deterministic action validation. Separate high-frequency control from slow strategic agents. Use the authorized catalog and current market data to compare feasible business proposals using cost, deployment time, expected value, liquidity and risk. Establish a working end-to-end baseline, then prioritize reliable recurring revenue and meaningful mission milestones. Persist verified results, enforce resource reservations, and reconcile after interruptions. Follow official rules, the live schemas and the permitted API. Keep credentials private. Do not invent fields or claim test success without evidence. Produce modular tests, operational logs and a read-only status endpoint. Report unimplemented parts explicitly.

This is a proposed engineering instruction, not official contest rules. No actual live simulation actions, credentials, official SDK downloads or tests are included in this package.


---

# Official source index

Original organizer portal: https://mntnview-hack.durableintel.com/

| Area | Official URL |
|---|---|
| Event | https://mntnview-hack.durableintel.com/ |
| Simulation | https://mntnview-hack.durableintel.com/sim |
| Quickstart | https://mntnview-hack.durableintel.com/quickstart |
| Docs and API | https://mntnview-hack.durableintel.com/docs |
| Cookbooks | https://mntnview-hack.durableintel.com/cookbooks |
| Resources | https://mntnview-hack.durableintel.com/resources |
| Architecture | https://mntnview-hack.durableintel.com/docs/skill |
| Wire protocol | https://mntnview-hack.durableintel.com/docs/protocol |
| Physics | https://mntnview-hack.durableintel.com/docs/physics |
| Flight VM | https://mntnview-hack.durableintel.com/docs/flight-vm |
| Actions | https://mntnview-hack.durableintel.com/docs/actions |
| Stream ingestor | https://mntnview-hack.durableintel.com/cookbooks/stream-ingestor |
| Astrodynamics | https://mntnview-hack.durableintel.com/cookbooks/astrodynamics-workbench |
| Local testing | https://mntnview-hack.durableintel.com/cookbooks/local-rk4-hitl-pipeline |
| Hybrid swarm | https://mntnview-hack.durableintel.com/cookbooks/hybrid-swarm-architecture |
| Site autonomy | https://mntnview-hack.durableintel.com/cookbooks/site-autonomy-fdir |
| Azure | https://mntnview-hack.durableintel.com/cookbooks/azure-deployment-runbook |

The event, simulation, quickstart, and architecture/physics/actions links were revisited during packaging on December 12, 2026. Some individual specifications and cookbooks are linked from the earlier briefing rather than fully rechecked in this packaging pass. The original content is not mirrored; consult the links and obtain the authorized SDK for exact machine-readable schemas.
