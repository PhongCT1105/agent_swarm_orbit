# Autonomous Economic Agent ("Captain") — Design

Date: 2026-12-12 · Team Starbound (`co-36931`) · Status: approved direction; answers folded in

## 1. Intent

The team wants every money decision in the Space Race match made by an LLM
agent, not by a person: what to design, buy, build, launch, deploy, repair,
scrap, trade, bid on and sell. People set the rules once; the agent plays.
Success is NEV rising over the remaining match (≈8,900 ticks, ≈6 real hours
from tick ~1164), with the agent visibly running autonomously (the event
judges autonomy, and the leaderboard tracks `inference_spend_usd` and
`value_per_inference_usd`).

Why this matters now: the last hand-made decision (3× SunSat-1 to
`sso_polar`, ticks 1086–1139) cost $796k and returned $43k. The satellites
wore out at ~2.5 % health/tick and burned out in ~36 ticks. A harness that
measures outcomes and enforces spending rules would have stopped after the
first unit.

## 2. Goals, non-goals, anti-goals

Goals
- Claude has access to **all 48 game actions** plus every read endpoint, and
  decides on its own.
- Hard guardrails enforced **in code**, outside the model, that Claude cannot
  talk its way past.
- The agent learns from what actually happened (receipts, telemetry, revenue)
  and carries those lessons between planning cycles.
- Runs unattended for the rest of the match; restart-safe; dry-run first.
- Every decision is auditable: what it saw, what it chose, why, what the gate
  said, what happened.

Non-goals
- Managed Agents / hosted sandbox (we host the loop ourselves; it must read our
  local SQLite and hold the game token locally).
- Multi-agent swarm, fine-tuning, RL, web UI.

Anti-goals (failure even if it "works")
- Cash falling below the reserve floor, or any credit drawn.
- Duplicate or replayed spending after a crash or retry.
- Burning the free telemetry quota and paying DSN fees ($6,000/MB) by polling.
- Leaking the game token or Anthropic key into prompts, logs or git.
- Repeating a known-losing design without new evidence.

## 3. Constraints (from the live API and our data)

- Actions: `POST /v1/company/actions`, ≤64 actions/batch, idempotency key;
  HTTP 200 = queued only — truth arrives as `action_receipt` on the stream.
- Compact telemetry `GET /v1/company/telemetry`: 2 free pulls per 16 ticks;
  the stream ingestor (already running) supplies everything else for $0.
- Paid test stands: flight $2,000, autonomy $750 (`hitl_*_fee_usd`).
- Credit line: 2 % fee + 0.015 %/tick; subtracts from NEV.
- Off-Earth repair requires a co-located Fabricator / ShipyardCore /
  FrameMobile plus structural_parts + avionics.
- Off-Earth assemblies must have site autonomy bound; thermal runaway >395 K
  costs −28 % health/tick.
- Action schema source of truth: `GET /v1/schema` (48 kinds, required fields,
  enums). ICD docs: `/docs/{protocol,actions,physics,flight-vm}`, `/SKILL.md`.
- ~1 tick ≈ 2.5 s real time; 8.64 sim hours per tick.

## 4. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | Menu of ~6 vetted playbooks; Claude picks + parameterises | Safest, fastest to build; cannot discover new businesses |
| **B (chosen)** | **Full harness: Claude gets every action + read tool; a code-side policy gate checks each batch** | Can find P2P/RFP/utility businesses and adapt; needs a strong gate and good observability |
| C | Managed Agents (Anthropic-hosted loop and sandbox) | Less code to host, but our state lives in local SQLite and the game token must stay local; user asked for a harness they own |

The user chose B.

## 5. Architecture

```
            WS stream ──► ingestor (exists) ──► SQLite (exists)
                                                   │
   ┌───────────────────── agent daemon ────────────┼──────────────────────┐
   │                                               ▼                      │
   │  Fast loop (every tick, no LLM)        State digest builder          │
   │   • thermal/health reflexes             (from DB + cached snapshot)  │
   │   • trigger detection ──────────────┐          │                     │
   │                                     ▼          ▼                     │
   │                       Planner cycle (Claude Opus 5.5, tool loop)     │
   │                        read tools ── act tool ── memory tools        │
   │                                        │                             │
   │                                        ▼                             │
   │                         Policy gate (code)  ── reject reason ──► LLM │
   │                                        │ approve                     │
   │                                        ▼                             │
   │                         Outbox + idempotent dispatch (exists)        │
   └────────────────────────────────────────┼─────────────────────────────┘
                                            ▼
                               receipts/telemetry → outcome tracker → lessons
```

### 5.1 Planner cycle (the LLM)

- **Surface:** Claude API, self-hosted **manual tool loop** (we must intercept
  every action call with the gate before it runs). Python `anthropic` SDK.
- **Model:** `claude-opus-5-5`, adaptive thinking, `effort: "high"`,
  streaming with `get_final_message()`, `max_tokens` 64k, server-side refusal
  fallbacks (`betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`).
- **When it runs:** every 20 ticks (~50 s), or immediately on a trigger:
  `thermal_runaway`/`impact`/`subsystem_fault` alerts, failed receipt,
  `order_fill`, `dm_received`, new RFP, cash change > $100k. Never two cycles
  at once.
- **Context per cycle (fresh conversation, bounded):**
  1. Frozen system prompt: role, objective (maximise final NEV, risk-adjusted),
     game rules digest, guardrail list, how the gate works, tool usage rules.
     Cached (`cache_control`), never contains timestamps.
  2. Tool definitions (deterministic order) — cached with the system prompt.
  3. User message: state digest (cash, NEV, off-Earth value, assets with
     health/temp/node, inventories, in-transit, market sectors, open
     orders/contracts/RFPs, remaining ticks), events and receipts since last
     cycle, the last ~10 decisions with their realised outcomes, and the
     standing lessons list.
- **Turn limit:** ≤25 tool round-trips per cycle; task budget beta
  (`task-budgets-2026-03-13`) of ~60k tokens so it paces itself.
- **Ends with** a short structured cycle report (what it did, expected NEV
  effect, what to check next cycle) saved to the journal.

### 5.2 Tools exposed to Claude

Read tools ($0, served from DB/cache wherever possible):
- `get_state` — latest digest; refreshes compact telemetry only if the free
  quota allows (tracked), otherwise returns the cached snapshot with its age.
- `get_market` — macro sectors, orderbook, spot prices by hub.
- `get_catalog` — module/node/spaceport/recipe lookup by id or filter (the
  full catalog is 227 KB; never dumped whole).
- `get_events`, `get_receipts`, `get_flights` — filtered by tick/category/asset.
- `get_asset_history` — per-assembly health/temp/revenue time series and
  measured wear rate, lifetime, revenue/tick.
- `get_leaderboard`, `get_rfps`, `get_listings`, `get_comms`, `get_contracts`.
- `read_docs` — ICD section text (protocol/actions/physics/flight-vm/skill),
  fetched once and cached on disk.
- `get_action_schema` — the `/v1/schema` entry for one or more kinds.
- Local engineering ($0): `solve_azimuth`, `plan_transfer`, `run_twin`
  (RK4 flight sim), `validate_program` (VM compile check), `economics`
  (payback/NPV calculator using measured wear).

Act tools (all go through the gate):
- `submit_actions(actions[], rationale, expected_value_usd, confidence)` —
  any of the 48 kinds; validated against `/v1/schema` required fields and
  enums before the gate. ≤64 per call.
- `run_test_stand(kind: flight|autonomy, body)` — paid; test budget applies.

Memory tools:
- `record_lesson(text, evidence)` / `retire_lesson(id)` — persistent lessons
  shown every cycle (seeded with the SunSat/sso_polar findings).
- `set_watch(condition, note)` — ask the fast loop to wake the planner when a
  condition is met (e.g. "asm-X health < 0.5").

### 5.3 Policy gate (code; Claude cannot override)

Every `submit_actions` batch is priced and checked; any violation rejects the
whole batch with a machine-readable reason returned to Claude as an
`is_error` tool result so it can revise.

| Rule | Default |
|---|---|
| Cash reserve floor (cash after batch) | $500,000 (user decision) |
| Max estimated spend per cycle | $300,000 |
| Max estimated spend per rolling 60 min | $600,000 |
| `draw_credit` | blocked |
| Paid test stands | $5,000 total budget |
| Pilot rule: a (blueprint, destination node) pair with no measured history | max 1 unit until ≥10 ticks of telemetry exist |
| Known-losing pair (lesson flagged, payback > remaining lifetime) | blocked unless rationale cites new evidence |
| P2P escrow / RFP bond | counted as spend |
| Irreversible (`scrap_assembly`, `delete_*`, `cancel_*`) | allowed, flagged in journal |
| Kill switch | file `data/STOP` present → nothing dispatched |
| LLM spend cap | $150 for the match (tracked from `usage`) → planner pauses, fast loop continues |

Cost estimation: `spot_trade` = live spot price × tonnes; `build_assembly` =
blueprint `import_cost` × Earth markup (packed kit receipts show actual);
`build_earth_pad`, `propose_p2p_contract` payment, RFP 10 % bond, market buy
orders = limit × qty; launches = propellant already counted at purchase. Unknown
costs are estimated conservatively from the catalog; actual receipts are
reconciled into the rolling-spend ledger.

### 5.4 Fast loop (every tick, deterministic)

- Thermal reflex: bus > 340 K → `set_policy duty_cycle` down; > 370 K →
  duty 0. (Claude is told; it can also upload better `step_site` programs.)
- Detects triggers and watches; schedules a planner cycle.
- Existing `FirstOrbitMission` logic is retired (Claude owns launches).

### 5.5 Outcome tracking and memory

- `decisions` table: cycle id, tick, digest hash, actions, gate verdict,
  rationale, expected value, confidence, idempotency keys.
- `outcomes` job links receipts and later telemetry/revenue back to the
  decision (e.g. revenue earned by assets created by that decision, wear
  rate, cash delta) so the next cycle sees "you predicted X, got Y".
- `lessons` table, seeded with: SunSat-1 at `sso_polar` wears ~2.5 %/tick
  and dies in ~36 ticks; repair needs a robotic module; `sso_polar` has 100 %
  collision risk; compute market is saturated (>250 %).

### 5.6 Modes and operation

- `python -m groundseg agent` — dry-run (default): full loop, gate runs,
  approved actions go to outbox as `dry_run`, nothing sent.
- `python -m groundseg agent --live` — dispatches.
- `python -m groundseg agent status|journal|lessons` — inspect.
- Credentials: `ant auth login` or `ANTHROPIC_API_KEY` in `.env` (gitignored);
  game token unchanged. Neither ever appears in prompts or logs.
- Requires the ingestor to be running (it is the source of state).

## 6. Decided by the user

- Full harness, all actions (approach B), LLM-driven, user makes no manual
  calls.
- Anthropic model family.
- **The agent takes over the account**: it is the only thing that sends
  actions once running; other operators (teammates, other Claude sessions,
  the old daemon) stop. It inherits the assets already in orbit (3 SunSats +
  repair bot at `leo_freeflyer`, earning beamed power as of tick ~1476).
- **Cash floor $500k** (cash was $1.28M at tick 1476).
- **Go-live:** ~10 minutes of dry-run, checked in the journal, then the user
  runs one command (`agent run --live`).
- Build speed matters (≈6 h of match left): ship a working core first, built
  in parallel by several agents.

## 7. Builder's calls (proposed, changeable)

- Guardrail numbers in §5.3, the 20-tick cadence and trigger list, the $150
  LLM cap, Opus 5.5 at `high` effort.
- One generic `submit_actions` tool validated against `/v1/schema` rather than
  48 separate tools (keeps the cached tool prefix small; the schema is
  served on demand via `get_action_schema`).
- Code layout: `groundseg/agent/` (`llm.py` loop, `tools.py`, `gate.py`,
  `digest.py`, `memory.py`, `costs.py`), new tables in `db.py`, CLI wiring in
  `__main__.py`, tests with fake Anthropic and fake game clients.

## 8. Open risks

- Cost estimation for unusual actions may be wrong → conservative defaults +
  receipt reconciliation.
- Opus latency (tens of seconds per cycle) vs 2.5 s ticks → the fast loop
  covers reflexes; the planner only makes strategic moves.
- The agent may find nothing profitable; "hold cash" is a valid outcome and
  is cheaper than a bad launch.
