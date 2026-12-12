# Submission kit (draft): due 15:00 PST

Requirements, from `data/docs/skill.md` §Final Tournament Submission Deliverables:

1. `github_repo_url`: an open `https://github.com/<owner>/<repo>` with the harness, the flight GNC, site autonomy, telemetry and planning code, and a README.
2. `video_url`: a public `https://` link to a video of at most 60 s. It should show the swarm orchestration and in-world milestones.
3. `architecture_notes` (optional, ≤ 2,000 chars). A draft is below.

Submit with the `submit_project` MCP tool or `POST /v1/company/submission`. Check the result with `get_submission`. As of tick 2990 the snapshot shows `team.submission = null`, so nothing has been submitted yet.

## Pre-flight (in order)

- [ ] Commit and push the untracked code: `groundseg/`, `tests/`, `GROUND_SEGMENT.md`, `requirements.txt`, `docs/superpowers/`. Add a root `README.md` built from the section below.
- [ ] Check for secrets before pushing. Run `git grep -nE "sr-[0-9a-f]{6,}"` on the tracked files. Confirm that `mcp.json`, `.env` and `data/` stay ignored. They are already in `.gitignore`.
- [ ] Make the repo public: `gh repo edit PhongCT1105/microsoft-hackathon --visibility public --accept-visibility-change-consequences`.
- [ ] Record the video, upload it with public or unlisted access, and copy the link.
- [ ] Run `submit_project` with the repo URL, the video URL and the notes. Then confirm `get_submission.complete == true`.

## One-minute demo script (about 60 s, 6 shots)

Show real logs, receipts and numbers only. Chapter 8 says: "show actual logs and receipts… what is genuinely autonomous, how it recovered, what was not completed."

| t (s) | Shot | What to show | Source |
|---|---|---|---|
| 0–8 | **Org chart** | The topology diagram from the README: CEO / Capital Committee, 7 department agents, memo board, and code-side Risk & Audit. One line: "a company run by an organization of Claude agents, not one bot". | README, `groundseg/agent/org.py` |
| 8–20 | **Live decisions** | The runner log for one cycle. Departments propose in parallel, and the CEO approves or rejects with a rationale. Then come the gate verdict and the dispatch with its idempotency key. | `data/spacey_agent_live.log`; `agent_proposals` / `agent_decisions` tables |
| 20–30 | **Safety catch** | A batch that the policy gate or the test stand stopped. Examples: a "losing pair" rejection (SunSat at sso_polar lost $753k before), a reserve-floor or per-cycle cap rejection, a weather scrub held rather than overridden, or a qualification run that failed before a $260k+ launch. **Use a real log line. Do not stage one.** | gate verdicts in the log; `agent_spending_limits`; test-stand receipts |
| 30–42 | **Launch / milestone** | The `ORBIT ACHIEVED (flt-…)` receipt with apoapsis, periapsis and azimuth. Then the `deploy_kit` receipt and the asset appearing at its node. Finish with `milestone_status`: which milestones we have, how many rivals have each one, and our next one with its steps. | receipts; `milestone_status` |
| 42–54 | **Learning loop** | A graded decision becoming a lesson. "SunSats at sso_polar wear 2.5 %/tick, die in about 36 ticks, mission lost $753k" turned into a gate rule that blocks that blueprint and node pair. Also show the department track record and trust weights the CEO now sees, and a forecast with its measured skill. | `agent_lessons`, `agent_outcomes`, `get_track_record`, `get_forecast` |
| 54–60 | **Close** | The leaderboard row (NEV and rank) and the milestone line. One sentence on what is autonomous: everything after `--live`; the humans only hold the STOP file. | `milestone_text` |

What is honest to show today:

| Company | Status |
|---|---|
| Starbound `co-36931` (same harness, earlier) | Earth orbit at t787 (`flt-37334`, 152 × 208 km, az 189.3°). Off-Earth infrastructure from t777. High orbit at `meo_ring` from t2334. Beamed-power revenue of $4.76M. |
| SpaceY `co-38349` (live) | No milestone yet. Launcher `asm-38830` is built and the ascent program `gnc-39080` is uploaded, but it is unfueled and unbound. |

If SpaceY reaches orbit before about 14:30, film SpaceY. If not, film the Starbound receipts and label them as the earlier run.

## README section (paste into a root `README.md`)

```markdown
# Autonomous Space Program: a company run by an organization of agents

An autonomous swarm that designs vehicles, writes flight software, launches, operates and trades in the
shared Space Race world. It runs from a persistent ground segment and needs no human in the loop after
`--live`.

## Topology: hub-and-spoke plus blackboard

                       CEO / Capital Committee (Claude)
              approves capex · sets department budgets · strategy memos
                 ▲ proposals                           │ budgets / decisions
  ┌──────────┬───┴──────┬──────────┬──────────┬────────┴─┬──────────┬────────────┐
  Market     Engineering Launch &   Fleet Ops  Treasury & Business   Exploration
  Intel      & Design    Logistics  (FDIR)     Trading    Development & Research
  └──────────┴──── memo board + lessons + decision journal (shared SQLite) ──────┘
             Risk & Audit = deterministic code (policy gate + safety layer)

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
- `milestones.py`: tracks event milestones (orbit, off-Earth infrastructure, sustained industry, safe
  return, booster recovery, high orbit, escape, landing, shipyard) for us and for rivals, with next steps.

## Ground segment

The ground segment is a WebSocket stream ingestor with an SQLite WAL store (`groundseg/ingestor.py`,
`db.py`). It also includes a J2000 ephemeris, a Lambert solver and porkchop search (`astro/`), a
launch-azimuth solver, a Python-subset VM checker and an RK4 twin (`twin/`), and flight software
(`flightsw/ascent.py`, `booster_landing.py`). See `GROUND_SEGMENT.md`.

## Run

    python3 -m groundseg ingest              # persistent stream ingestor ($0, read-only)
    python3 -m groundseg daemon --live       # control loop
    python3 -m unittest discover -s tests -t .
```

## `architecture_notes` draft (≤ 2,000 chars; fill in the final NEV)

> The company is run by an organization of 8 Claude agents: a CEO/Capital Committee and 7 departments
> (Market Intel, Engineering, Launch & Logistics, Fleet Ops/FDIR, Treasury, BizDev, Exploration). The topology
> is hub-and-spoke plus a blackboard. Each department owns a disjoint set of the 48 action kinds, has its own
> LLM and capital budget, and proposes in parallel each cycle. The CEO allocates capital. Deterministic code
> is Risk & Audit: a policy gate prices and checks every batch (reserve floor, spend caps, blocked credit,
> blueprint and node pairs that lost money before), and a safety layer freezes capex on drawdowns or failure
> streaks. Spending limits are agent-tunable only inside hard bounds. A persistent SQLite WAL ingestor keeps
> the full stream past the 32-tick server window. A learning loop grades every decision against its outcome,
> calibrates department trust and writes lessons back into prompts and gate rules. Trajectories come from our
> own J2000 ephemeris, Lambert/porkchop search and a launch-azimuth solver. Ascents are flown by our own
> Python-subset GNC, validated on a local RK4 twin (200/200 dispersed flights) and a HITL stand. A milestone
> tracker steers the organization to the next milestone (orbit → off-Earth infrastructure → revenue →
> safe return → escape). Final NEV: $___ (rank __).
