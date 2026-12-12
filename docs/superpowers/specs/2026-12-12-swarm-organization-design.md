# Swarm Organization ("Starbound Inc.") — Design

Date: 2026-12-12 · Supersedes the single-planner topology in
`2026-12-12-autonomous-economic-agent-design.md` (gate, memory, state tools are reused).

## Why

The user wants the company run like an organization of agents — swarm intelligence with its own
topology — not by a person and not by one monolithic planner. Each department is a Claude agent with
its own mission, domain skills, owned game actions, LLM budget and capital budget. A CEO agent
allocates capital between them. Code (the policy gate) is Risk & Audit.

## Topology: hub-and-spoke + blackboard

```
                    CEO / Capital Committee  (Opus 5.5, effort high)
              approves capex · sets budgets · strategy memos
                 ▲ proposals                     │ budgets / decisions
  ┌──────────┬───┴──────┬──────────┬──────────┬──┴───────┬──────────┐
  Market     Engineering Launch &   Fleet Ops  Treasury & Business   Exploration
  Intel      & Design    Logistics  (FDIR)     Trading    Development & Research
  └──────────┴──────────┴──── memo board + lessons (shared SQLite) ───┴──────────┘
                 Risk & Audit = policy gate (code, cannot be overridden)
```

- Spokes run **in parallel** (thread pool), each a self-hosted Claude tool loop.
- Lateral coordination via the **memo board** (to a department, the CEO, or all).
- Shared long-term memory: **lessons** (seeded with the SunSat/sso_polar failure) and the decision journal.

## Departments (7) + CEO

| Department | Owns (game actions) | Cadence | Petty cash | LLM cap | Effort |
|---|---|---|---|---|---|
| CEO / Capital Committee | decides proposals, sets budgets | when proposals pending | — | $35 | high |
| Market Intelligence | none (memos only) | 20 ticks | — | $12 | low |
| Engineering & Design | blueprints, vehicles, flight software, site autonomy | 40 | — | $22 | high |
| Launch & Logistics | build, fuel, launch, deploy, cargo/propellant moves, spot buys | 40 | — | $18 | medium |
| Fleet Ops (FDIR) | set_policy, repair, scrap, repack, bind autonomy, power | 20 + alerts | $50k/cycle | $25 | medium |
| Treasury & Trading | market orders, spot trades, repay credit | 40 | $20k/cycle | $10 | low |
| Business Development | RFPs, P2P contracts, consortia, listings, tariffs, pads, comms | 40 | — | $15 | medium |
| Exploration & Research | surface scans, mass driver, paid test stands | 60 | — | $13 | medium |

Total LLM cap $150 for the match (per-department caps enforced in code; the global cap too).
Every one of the 48 game actions has an owner; a department cannot act outside its charter.

## Money flow

1. Department files a **proposal** (actions + rationale + expected NEV gain + evidence), or runs
   **routine** actions within petty cash.
2. CEO sets **department budgets** (sum ≤ cash − $500k reserve) and **approves/rejects**.
3. Approval spends from the department budget and sends the batch through the **gate**
   (reserve floor $500k, $300k/cycle, $600k/hour, no credit, pilot rule, losing-pair block,
   $5k test budget, STOP file).
4. Dispatcher posts with deterministic idempotency keys (dry-run unless `--live`).
5. Receipts/telemetry flow back into the next cycle's digest; departments record lessons.
   Reinvestment = the CEO moving budget toward departments whose spending measurably pays.

## Run

```bash
python -m groundseg ingest                 # must be running (state source)
python -m groundseg agent org              # print the org chart
python -m groundseg agent run              # dry-run organization
python -m groundseg agent status|journal|lessons
python -m groundseg agent run --live       # the user flips this after ~10 min of dry-run
touch data/STOP                            # kill switch
```

Code: `groundseg/agent/{org,swarm,llm,runner,gate,costs,schema,memory,state,digest,tools}.py`.

## Capability modules (added)

| Module | What it gives the organization | Used by |
|---|---|---|
| `signals.py` — signal detection | Market shifts (>10% price moves, saturation crossing 1.0), rival moves (NEV/off-Earth jumps, top-3 alerts), asset early warning (wear, heat trend, lost contact), revenue stalls, **external spend** (cash moving that the agent didn't spend), weather changes, open RFPs. Alerts wake the organization immediately. | Market, Ops, Eng, BizDev, Exploration, CEO; runner triggers; digest |
| `launch.py` — launch improvement | `plan_launch` builds a checked, ordered batch (vehicle, fuel buys ≤500 t each, refuel, azimuth-solved `launch_transit` with kits) plus deploy follow-ups, and lists problems (overweight, unknown kits, debris risk, weather). `launch_history` gives success rate and measured cost per tonne; `launch_window` gives weather go/no-go. | Launch, BizDev, Exploration, CEO |
| `safety.py` — safety layer | Circuit breakers on top of the gate: NEV/cash drawdown >15% in 200 ticks, ≥3 failed receipts in 40 ticks, or external spend → **capex frozen for 60 ticks** (routine ops still allowed). Duplicate-batch guard, batch rate limit (12/cycle), launch preflight (vehicle present and fuelled), receipt reconciliation. Fails closed. | every batch (before the gate); Ops, Launch, Treasury, CEO |
| `strategy.py` — dynamic budget strategy | Match phases (build → compound → harvest → endgame) with max payback per phase, dynamic reserve floor (≥ 2× last-hour burn), department scorecards with revenue attribution and ROI, phase-weighted budgets tilted by ROI, auto-seeding of empty budgets so the company never stalls. | CEO, Treasury; pre-cycle hook; digest |

## Team switch (tick ~2000)

The original company (Starbound, co-36931) is abandoned. The organization now runs **Nemo (co-38269)**,
home spaceport `earth_reykjavik` (64°N: polar/SSO cheap, equatorial expensive), starting from $4.0M and no
hardware in space. Its state lives in `data/nemo.sqlite3`; run every command with
`GROUNDSEG_DB=data/nemo.sqlite3`. The company name and home spaceport are read live from `whoami`; the
lessons learned by Starbound carry over as game knowledge.
