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
