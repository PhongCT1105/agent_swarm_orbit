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
