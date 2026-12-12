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
