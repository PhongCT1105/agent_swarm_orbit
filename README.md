# Autonomous Space Program: a company run by an organization of agents

An autonomous swarm that designs vehicles, writes flight software, launches, operates and trades in the
shared Space Race world. It runs from a persistent ground segment and needs no human in the loop after
`--live`.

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
- `nemo_flight_programs` tool (Engineering, Launch, CEO): the twin-qualified ascent and booster-landing
  programs (`nemo-ascent-r35`, `nemo-booster-asds-r1`) with source, lint result and two qualification runs, so
  the agents upload tested code instead of writing new programs. Both flew on the real server: two orbits,
  booster landed twice.

Spend controls (in `llm.py`, `org.py`): `SWARM_MODEL` sets the default model, `SWARM_MODEL_OVERRIDES`
(`ceo=claude-fable-5-2`) runs chosen agents on another model, priced per model, and `SWARM_CADENCE_MULT`
stretches meeting intervals. Cloud hosting, the status page and going live are in
[deploy/azure/README.md](deploy/azure/README.md).

```bash
python3 -m groundseg.agent.nemo_bridge envelope --payload 14.05 --min-dv 61.2
python3 -m groundseg.agent.nemo_bridge history
python3 -m groundseg.agent.nemo_bridge import-history    # copy Nemo's packets into data/groundseg.sqlite3
```

## Keys and settings

No keys are in this repository. Two templates show where yours go:

- **Your machine:** `cp .env.example .env` (git-ignored). Only `SPACERACE_API_TOKEN` and `ANTHROPIC_API_KEY`
  are read from it; export the settings below in your shell.
- **The Azure VM:** `/etc/nemo/nemo.env` (mode 600). `deploy/azure/install.sh` creates it, and
  [deploy/azure/nemo.env.example](deploy/azure/nemo.env.example) shows every line. The systemd services
  load all of it.

| Name | Needed | What it is |
|---|---|---|
| `SPACERACE_API_TOKEN` | yes | Your Space Race team token (`sr-…`) |
| `ANTHROPIC_API_KEY` | for the swarm | Claude API key (`CLAUDE_API_KEY` also works) |
| `SWARM_MODEL` | no | Default model, `claude-opus-5-5` |
| `SWARM_MODEL_OVERRIDES` | no | Per-agent models, e.g. `ceo=claude-fable-5-2` |
| `SWARM_CADENCE_MULT` | no | Above 1, departments meet less often |
| `NEMO_LLM_ROUTE` | no | `direct` (Claude API) or `durable` (Durable Intelligence proxy) |
| `DI_API_KEY`, `DI_PROJECT`, `DI_ANTHROPIC_BASE_URL` | only for `durable` | Durable Intelligence key (`dik_…`), project (`prj_…`) and proxy URL |
| `NEMO_ROOT`, `NEMO_DB` | no | Where the Nemo ground segment and its store are (default: the parent folder) |
| `GROUNDSEG_DB` | no | The swarm's SQLite store (default `data/groundseg.sqlite3`) |
| `SPACERACE_BASE_URL` | no | Game server URL |

Azure needs no key file: sign in with `az login` before running `deploy/azure/provision.sh`.

## How Nemo uses Claude, Azure and Durable Intelligence

### Claude (Anthropic): builds the system and runs the company

**Claude Code built it.** The Nemo ground segment (RK4 twin, flight-VM linter, ingestor, daemon), the
Reykjavik flight programs, the bridge into this swarm, the Azure deploy kit, the status page, the landing page
and the review video were all written with Claude Code.

**Claude runs the company.** Every agent is a Messages API tool-use loop (`groundseg/agent/llm.py`,
`run_agent`):

| Agent | Model | Effort |
|---|---|---|
| CEO (approves or rejects every proposal, up to 16 turns) | `claude-fable-5-2` | high |
| Engineering & Design | `claude-opus-5-5` | high |
| Launch, Fleet Ops, BizDev, Exploration, Strategy Review | `claude-opus-5-5` | medium |
| Market Intelligence, Treasury | `claude-opus-5-5` | low |
| Site supervisors (`sup:<pad>`), spawned per spaceport | `claude-opus-5-5` | low |

- Streaming (`client.beta.messages.stream`), adaptive thinking, and `output_config.effort` per department.
- Prompt caching on the system prompt, the tool list and the latest turn.
- Server-side fallback (`server-side-fallback-2026-07-01`, `fallbacks="default"`), so a refused request is
  retried on another model rather than failing the cycle.
- `eager_input_streaming` on tools, with each tool's input checked before it runs.
- Models are chosen per agent with `SWARM_MODEL` and `SWARM_MODEL_OVERRIDES`, and every call is priced at the
  model that answered.
- Budgets in code: $150 for all Claude calls (`TOTAL_LLM_CAP_USD`), a cap for each department, and $35 for the
  CEO. An agent that reaches its cap stops calling Claude.

The models propose and decide, but they never touch money directly. Every approved action goes through
`gate.py`: a $500k cash floor, at most $450k per cycle and $600k per hour, borrowing blocked, and a STOP file
that halts everything.

**Usage on 12 December 2026:** 2,123 calls for $103.24 (Fable 5.2: 154 calls, $17.68; Opus 5.5: 1,969 calls,
$85.55). Moving the departments from Fable to Opus cut a full decision cycle from $6.80 to $1.22. Running live
at the normal meeting rate cost $20–40 an hour.

### Microsoft Azure: keeps it running with the laptops closed

One Ubuntu VM, `nemo-ground` (`Standard_B2als_v2`, Sweden Central, resource group `nemo-rg`), runs as systemd
services that restart themselves:

| Service | Role |
|---|---|
| `nemo-ingest` | Saves every stream packet to SQLite before the game server drops it, 32 ticks later |
| `nemo-swarm` | The Claude organization above, live through a systemd drop-in |
| `nemo-status` | Read-only judge page on port 8080 (`/`, `/status`, `/logs`) |
| nginx | The landing page on port 80 |
| `nemo-backup.timer` | Hourly SQLite backup, keeps 48 |

- Secrets (`SPACERACE_API_TOKEN`, `ANTHROPIC_API_KEY`, the Durable keys) live only in `/etc/nemo/nemo.env`,
  mode 600, never in git.
- The network security group allows SSH only from the team's addresses, and opens only 80 and 8080 to the
  internet.
- Provisioned and updated with `deploy/azure/provision.sh` and `push.sh` (Azure CLI). It costs about $35–40 a
  month of the $200 Azure credit.

### Durable Intelligence: connected, not yet in production

The plan is to make long missions crash-safe: model pad build, fuelling, launch, arrival and kit deployment as
Durable workflows that advance only on verified receipts, so a restart never repeats an order.

What exists today:

- `make_client()` in `groundseg/agent/llm.py` has a `durable` route (`NEMO_LLM_ROUTE=durable`) that sends
  every Claude call through the Durable proxy. We worked out what the proxy expects: `Authorization: Bearer
  <dik_ key>` (`x-api-key` returns 401), a `DI-Project` header (400 without it), and the path
  `/v1/proxy/anthropic/messages` instead of the SDK's `/v1/messages` (404). The client rewrites the request
  to match.
- When we tested on 12 December, requests reached the proxy at the right path, but the proxy's upstream
  answered 502 "Upstream request failed" and then 503 "Upstream circuit is open". So the live swarm used
  the direct Claude API (`NEMO_LLM_ROUTE=direct`).
- That route is not committed yet: a teammate is wiring Durable workflows into the swarm, and this keeps the
  two from conflicting. The Durable workflow state machines themselves are not built yet.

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

