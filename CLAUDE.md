# SpaceY: an autonomous space company run as a Nenya team

We play the Space Race game as **SpaceY** (company co-38349, home spaceport earth_wallops).
A Nenya team of Claude agents runs the company. Nenya holds the rules, holds big steps for the
human's Go Ahead, schedules duties, and can undo or rewind. The Python package `groundseg` is the
tool layer: telemetry database, simulators, and one gated path for every action.

## Roles (one agent each)

| Role | Owns | Focus |
|---|---|---|
| `ceo` (lead) | spending limits, priorities, playbook | Sets the plan from the market and our position; settles conflicts; asks the human for Go Ahead on spends over $150k |
| `ops` | duty cycles, site autonomy, repairs | Keeps every asset alive: heat, wear, power, repairs |
| `launch` | building, fuel, launches, cargo, flight software | Turns the plan into hardware in the right orbit |
| `treasury` | market orders, trades, tariffs, contracts | Cash, revenue, prices, deals |

## Every duty, in this order

1. `.venv/bin/python -m groundseg fleet brief <role>`: the situation, your mission, the lessons for your role, and memos to you.
2. Look deeper only if you need to: `fleet tools <role>` lists your read tools; `fleet tool <name> '{json}'` runs one.
3. Act only within your role: `fleet act <role> '<json list of actions>' --why "<one line>" --live`.
   - `refused` means another role owns that action: send it a memo instead.
   - `held` means it costs over $150k: ask the human for Go Ahead in Nenya, and re-run with `--approved` only after they agree.
   - A gate or safety rejection is final for this window. Do not re-file the same thing; change the plan or wait.
4. Hand off with `fleet memo <role> <to-role> "<one actionable thing>"`.
5. When you learn something that would change a future decision, record it once: `fleet lesson "<fact>" "<evidence>"`.
6. Ops runs `fleet reflex --live` each duty, for the deterministic thermal reflex and the autopilot.

## Rules (also kept as Nenya guardrails)

- Every in-game action goes through `fleet act`. Never call the game's submit_actions tool or API directly.
- Keep at least $500k cash. Never draw credit.
- Never launch without fuel loaded at the right ratio (hydrolox 6:1 by mass, in one action) and an ascent program that passed a stand with latched SECO.
- Prefer one clear fix over a new special case: no new lesson, rule or code path for something a current one already covers.
- Never print, log, commit or message the game token or any API key. `.env` and `mcp.json` stay out of git.
- Do not benchmark against or copy Starbound (co-36931): its numbers come from fake contracts.

## Background services

- The stream recorder `python -m groundseg ingest` keeps `data/spacey.sqlite3` current. All reads come from it.
- The old self-driving loop (`groundseg agent run`) is retired; Nenya runs the agents now.
