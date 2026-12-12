# Autonomous Space Program: a company run by an organization of agents

An autonomous swarm that designs vehicles, writes flight software, launches, operates and trades in the
shared Space Race world. It runs from a persistent ground segment and needs no human in the loop after
`--live`.

## Runs on Nenya (Durable Intelligence)

The agents now run as a **Nenya team**. Nenya, the harness from Durable Intelligence, sits under Claude Code agents and keeps them on the rules for the whole job.

| Nenya provides | How SpaceY uses it |
|---|---|
| Agents and a team with a lead | `spacey-ceo` (lead), `spacey-ops`, `spacey-launch`, `spacey-treasury`, all Claude (Opus 5.5) working in this repo |
| Guardrails kept for the whole job | Cash floor $500k, a spend cap per 240-tick window, no launch without fuel at 6:1 and a SECO-qualified ascent program, each agent stays in its own lane, no secrets anywhere |
| Steps held for a human Go Ahead | Any single spend over $150k |
| Undo, rewind, one feed of every agent | Audit and recovery of every decision |

### Durable Intelligence API (live)

SpaceY is registered in its own Durable Intelligence project, over the API:

| Piece | Status |
|---|---|
| Undertaking "SpaceY autonomous space company" (`swarm_run`) | Running. Every action is recorded as an effect on it. |
| Action check (`POST /v1/actions/check`) | **Live.** Every action batch is checked online before our own prechecks, safety layer, gate and dispatcher (`groundseg/agent/durable.py`, `DurableGate`). |
| Rules: $500k reserve and a $150k hold, launch safety, role boundaries | Registered as `enforce`. They block once Durable compiles them; compilation returned a server error during the event. |
| Agents: spacey-ceo, spacey-ops, spacey-launch, spacey-treasury | Registered (self-hosted, Claude Opus 5.5). |
| Anthropic wire proxy | Supported with `DI_PROXY=1` (`durable_anthropic_client`). The upstream was down during the event, so model calls went directly to Anthropic. |

Credentials come from `.env` (`DURABLE_API_URL`, `DURABLE_API_KEY`, `DI_PROJECT_ID`, `DI_UNDERTAKING_ID`) and are never logged or committed.

`groundseg` is the tool layer the agents call (`python -m groundseg fleet ...`):

- `brief <role>`: the situation, the role's mission, its 8 most relevant lessons, and memos to it
- `tools <role>` / `tool <name> '{json}'`: read tools (market, repairs, launch windows, NEV, playbooks)
- `act <role> '<actions>' --why ... --live`: the only action path. It checks role ownership, holds anything over $150k, then runs lesson-derived prechecks, the safety layer, the policy gate and the idempotent outbox dispatcher
- `memo`, `lesson`, and `reflex` (the deterministic thermal reflex and autopilot)

`CLAUDE.md` is the shared playbook every agent reads.

## Topology: hub-and-spoke plus blackboard

```
                       CEO / Capital Committee (Claude)
              approves capex · sets department budgets · strategy memos
                 ▲ proposals                           │ budgets / decisions
  ┌──────────┬───┴──────┬──────────┬──────────┬────────┴─┬──────────┬────────────┐
  Market     Engineering Launch &   Fleet Ops  Treasury & Business   Exploration
  Intel      & Design    Logistics  (FDIR)     Trading    Development & Research
  └──────────┴──── memo board + lessons + decision journal (shared SQLite) ──────┘
        ▲ reports                                          ▲ reports
  Orbit Supervisors (one per orbit node we occupy) · Flight Supervisors (one per vehicle in transit)
  spawned and retired automatically from live telemetry; may only touch their own assets
             Risk & Audit = deterministic code (policy gate + safety layer)
```

- **Departments** (`groundseg/agent/org.py`): each is a Claude tool-use agent with its own mission, domain
  skills, *owned action kinds*, read tools, LLM budget, capital budget and cadence. A department can only
  propose or run the game actions it owns. For example, Launch owns `launch_transit`/`refuel_assembly`,
  Engineering owns `upload_flight_software`/`register_blueprint`, Ops owns `set_policy`/`repair_assembly`,
  and Treasury owns market orders. Routine actions run on petty cash. Capex goes to the CEO.
- **Cycle** (`swarm.py`): sense → departments propose in parallel → the CEO allocates capital → the gate
  checks → the idempotent dispatcher sends → learn.
- **Runner** (`runner.py`): the tick loop, reflexes (FDIR), wake triggers (alerts, fills, DMs, new RFPs), a
  dry-run outbox by default, and a kill switch (`data/STOP`).

## Safety layers (code, cannot be overridden by an LLM)

1. **Policy gate** (`gate.py`, `costs.py`): prices every batch. It enforces the reserve floor and the
   per-cycle/hour caps, validates the schema, blocks `draw_credit`, flags destructive kinds, and blocks
   pairs (blueprint, node) that lost money before unless new evidence is cited.
2. **Safety breakers** (`safety.py`): freeze capex on an NEV/cash drawdown, a run of failed receipts, or
   unexplained external spend.
3. **Spending limits** (`limits.py`): the CEO may retune caps only inside hard bounds. The reserve floor
   never goes below $500k. Every change is audited.
4. **Test before you fly**: launches pass a local RK4 twin (`groundseg/twin`, 200/200 dispersed flights)
   and a metered HITL qualification stand within a capped test budget.

## Intelligence

- `signals.py`: deterministic change detectors (health, thermal, cash, prices, RFPs).
- `forecast.py`: self-tuning online ensemble forecasts, with measured skill.
- `strategy.py`: match-phase budget strategy (build → compound → harvest → endgame).
- `learning.py`: grades every executed decision against outcomes, calibrates department trust, and
  mines lessons that feed the gate and the prompts.
- `launch.py`: turns "put these kits in that orbit" into a checked, ordered batch. It covers fuel,
  azimuth, weather and deploy follow-ups.
- `supervisors.py`: field agents spawned per orbit node and per flight; they watch health, heat and wear,
  throttle their own assets and file status reports to Fleet Ops, Engineering and the CEO.
- `finance.py`: the exact NEV formula (matches the leaderboard to the cent), project payback/NEV impact,
  beamed-revenue model with saturation pricing, credit economics.
- `missionops.py`: preflight checklist and thermal/power steady-state checks.
- `milestones.py`: tracks event milestones (orbit, off-Earth infrastructure, sustained industry, safe
  return, booster recovery, high orbit, escape, landing, shipyard) for us and for rivals, with next steps.

## Ground segment

The ground segment is a WebSocket stream ingestor with an SQLite WAL store (`groundseg/ingestor.py`,
`db.py`). It also includes a J2000 ephemeris, a Lambert solver and porkchop search (`astro/`), a
launch-azimuth solver, a Python-subset VM checker and an RK4 twin (`twin/`), and flight software
(`flightsw/ascent.py`, `booster_landing.py`). See `GROUND_SEGMENT.md`.

## Nemo bridge (company co-38269, earth_reykjavik)

`groundseg/agent/nemo_bridge.py` connects the swarm to the Nemo ground segment that sits next to this repo
(`$NEMO_ROOT`, default: the parent folder; its store is `var/ground.db`, override with `$NEMO_DB`). It is
local and free: no game actions, stands or LLM calls.

- `payload_envelope` tool (Engineering, Launch, Exploration, CEO): flies Nemo's RK4 twin with Nemo's
  Reykjavik flight software (`flight/ascent.py`, `flight/booster_asds.py`) and returns the largest payload
  with and without booster recovery, plus a verdict for a given `payload_t`.
- `nemo_ground_history` tool (Treasury, CEO): Nemo's saved receipts flagged `sent_by_nemo` (false = another
  controller used our token), receipted spend, cash series and stream gaps.

```bash
python3 -m groundseg.agent.nemo_bridge envelope --payload 14.05 --min-dv 61.2
python3 -m groundseg.agent.nemo_bridge history
python3 -m groundseg.agent.nemo_bridge import-history    # copy Nemo's packets into data/groundseg.sqlite3
```

## Run

    python3 -m groundseg ingest              # persistent stream ingestor ($0, read-only)
    python3 -m groundseg agent run           # agent organization, dry-run (add --live to act)
    python3 -m groundseg agent status|journal|org|signals|safety|budget|launch
    python3 -m unittest discover -s tests -t .

## Results (live match, company SpaceY)

- Tick 2876: the flight test stand caught a failing ascent program (v1 peaked at 179 km); v2 passed.
- Tick 3151: **first orbit** (184.6 x 307.8 km), matching the stand prediction; tick 3187 satellite deployed
  at `leo_return`; beamed-power revenue started within ~10 ticks.
- Milestones: first orbit, off-Earth infrastructure, sustained industry.

Design docs: `docs/superpowers/specs/`, gap audits: `docs/superpowers/gaps/`.

