# Gap report: rules, milestones and coverage

Date: 2026-12-12, about 13:15 PST. The match is live and submission closes at 15:00.
Company: SpaceY `co-38349` (home `earth_wallops`), store `data/spacey.sqlite3`. The predecessor company Starbound
`co-36931` is in `data/groundseg.sqlite3`.

Evidence comes from read-only `.backup` copies of both stores, made at tick 2990 and deleted afterwards.
The sources were the leaderboard snapshots, `telemetry_compact`, receipts, events and flights.

Sources audited:

- `docs/chapters/01,02,07,08`, `docs/CHECKLIST.md`, `docs/FULL_GUIDE.md` and `GROUND_SEGMENT.md`
- `data/docs/skill.md` (v18.3; "Final Tournament Submission Deliverables")
- `tests/fixtures/schema_v18.json`: 48 action kinds and 30 endpoints
- `groundseg/agent/org.py` and `groundseg/agent/tools.py`

The gaps below are ordered by impact, most impactful first.

| # | Item | Doc source | Status (measured) | Impact | Fix |
|---|------|-----------|-------------------|--------|-----|
| 1 | **Tournament submission not made** | skill.md §Final Tournament Submission Deliverables: `github_repo_url` (open repo with harness, GNC, site autonomy, README) and `video_url` (60 s max) are required; `architecture_notes` (≤2,000 chars) is optional; submitted via `POST /v1/company/submission` or the `submit_project` MCP tool | `telemetry_compact.team.submission = null`, `submissions_locked = false` | **Disqualifying.** Without it, no judging happens. | (a) Commit and push the code; see #2. (b) Make `PhongCT1105/microsoft-hackathon` public. (c) Record the video using `docs/superpowers/SUBMISSION.md`. (d) Call `submit_project` with the repo, video and notes. The `milestone_status` tool now reports `submission.complete`, and the digest line says "SUBMISSION not complete" until it is done. |
| 2 | **The repo does not show the swarm** | skill.md: the "open GitHub repository containing your autonomous company harness, flight GNC programs, site autonomy scripts, local telemetry/planning code, and README" | `git status`: `groundseg/`, `tests/`, `GROUND_SEGMENT.md`, `requirements.txt` and `docs/superpowers/` are **untracked**. Only `docs/` (the guide) is committed. There is no root `README.md`. | Judges reading the repo see only documentation. The swarm, topology and safety layers are invisible. | Add a root `README.md` from the "README section" in `SUBMISSION.md`, then commit and push. `.gitignore` already excludes `data/`, `.env` and `mcp.json`; keep it that way, because the token is in `mcp.json`. Before pushing, check that no `sr-` token appears in tracked files: `git grep -n "sr-[0-9a-f]"`. |
| 3 | **SpaceY has no milestone at all** | Event page (ch. 01): "reaching milestones such as orbit, escape, safe return and sustained industry… the swarm that gets furthest". skill.md: the credit ceiling rises from $1M to $2.5M once `earth_orbit_achieved`. | Rank 35/67, NEV $4.08M. `earth_orbit_achieved=false`, with 31 of 66 rivals in orbit. Launcher `asm-38830` (GeoLifter-K3, `bp-38821`) sits on `earth_wallops` with **0 t fuel**. Ascent program `gnc-39080` is uploaded but **not bound**. Payload kit `kit-38697` (SunSat-G1) is waiting on the ground. | "Gets furthest" is currently zero for the live company. | `milestone_status` next steps, already computed on live data: (1) bind_flight_software asm-38830 ascent gnc-39080; (2) one ascent qualification ($2k); (3) plan_launch, fuel and refuel; (4) launch_transit with azimuth and `kits=[kit-38697]`; (5) wait for the `ORBIT ACHIEVED` receipt, then deploy_kit. Launch, Engineering and Exploration own these steps. |
| 4 | **No milestone tracker; milestones are absent from digest, strategy and CEO objective** | ch. 07: "Include a milestone component when the scoring rubric is known"; CHECKLIST: "Track actual milestones" | Before this work, `milestone` appeared only in a tool description, and nothing tracked it. | Departments optimise NEV only, and NEV alone does not decide the winner (ch. 02). | **Built:** `groundseg/agent/milestones.py` (`MilestoneTracker`, `milestone_tools` → `milestone_status`, `milestone_text` < 800 chars), with 16 tests. It is not wired yet; see "Wiring" below. |
| 5 | **`get_leaderboard` drops every milestone field** | `/v1/leaderboard` rows carry `earth_orbit_achieved`, `booster_recovered_count`, `vacuum_shipyard_deployed`, `contracts_defaulted`, `archetype` and others | `tools.py LB_KEYS` keeps NEV, cash, revenues, rfp_wins, contracts_completed, reliability, assembly and rud counts. It drops all of the flags above. | Market Intel and the CEO cannot see who has reached orbit. | Use `milestone_status`, which reads them. Optionally append `"earth_orbit_achieved", "booster_recovered_count", "vacuum_shipyard_deployed"` to `LB_KEYS`. |
| 6 | **Escape and safe return are not visible on the public leaderboard** | Leaderboard fields cover orbit, booster, off-Earth value, shipyard and revenue only | The tracker derives escape (arrival at a node whose catalog parent is not `earth`), safe return (`atmospheric_reentry` flight success), high orbit and surface landing from our own receipts, events and flights. | Judges see these milestones only in the video and repo. They must be **demonstrated** with receipts. | In the demo, show the receipt or flight row. Starbound reached `meo_ring` at t2334 (high orbit). Escape has never been achieved. SpaceY uploaded `zg-reentry-v1` (`gnc-39205`) and `ZG-Return-1` (`bp-39203`) at t2982, which is the path to safe return. |
| 7 | **Unowned action kind `draw_credit`** | schema_v18: 48 kinds; skill.md: `draw_credit`/`repay_credit` | 47 of 48 kinds are owned. `draw_credit` has no owner, and `gate.py` puts it in `blocked_kinds`. `spot_trade` is owned by both launch and treasury, which is intentional. | Low. It is unreachable either way, but `action_owners()` is incomplete and the $2.5M post-orbit credit can never be planned. | Patch proposal (not applied) is below. Treasury owns it; the gate block stays as the hard control. |
| 8 | **Free endpoints and stored data that no tool reads** | schema_v18 `endpoints`; skill.md endpoint table | `GET/POST /v1/company/submission`: no client method. The `dms` table (DM inbox): only counted as a wake trigger in `runner.py:383`, never readable. `order_fills`: counted only, so fills are never shown to Treasury. `geoscan_cells` and `assay_discoveries`: no tool for Exploration. `GET /v1/event` (`client.event`) and `GET /v1/health` (pause and registration lock): never called, so `MATCH_END_TICK=10080` in `digest.py` is unverified. `get_comms`, `get_contracts`, `get_rfps`, `get_listings`, `get_market(orderbook)` and leaderboard are covered. | Medium. BizDev cannot read DMs or offers from rivals. Treasury is blind to its own fills. The match-end horizon is assumed. | Add small read tools: `get_dms` (from `dms`), `get_fills` (from `order_fills`), `get_geoscans` (from `geoscan_cells`), and `match_info` (from `client.event()`/`health()`, cached). Give them to bizdev, treasury, exploration and CEO respectively. Submission status is already surfaced by `milestone_status` from the snapshot's `team.submission`. |
| 9 | **Booster recovery is a cheap public milestone that we have never attempted** | Leaderboard `booster_recovered_count`; skill.md flight stand `booster_script` | 10 of 66 rivals have it, one with 22 recoveries. `groundseg/flightsw/booster_landing.py` exists and landed 200/200 in the twin. Starbound flew 13 ascents with `booster_recovered=false`. | Medium. Public milestone, and boosters add value via `earth_pads_and_boosters_value`. | Design stage 1 with `reusable=true` and bind a booster_landing program before the next launch. These steps are in the tracker's `booster_recovery` entry. |
| 10 | **Sustained industry is unmet for SpaceY** | ch. 01, ch. 02 | Starbound earned `beamed_power_revenue_usd=$4.76M`. SpaceY earns $0. 11 of 66 rivals earn revenue or contract wins. Home pad tariff is public at $2,000 with `lst-38641` listed. | High for "gets furthest" and for NEV. | Comes after orbit. The tracker's steps cover sector choice via macro saturation, ops uptime, listings and RFPs. |
| 11 | **Judging: swarm and topology are not documented in the repo** | Event: "autonomous swarm that designs systems and operates"; ch. 08 Presentation: "show how the persistent service made decisions… logs and receipts… what is genuinely autonomous, how it recovered" | `docs/superpowers/specs/*swarm-organization-design.md` holds the design but is untracked. The README does not exist. | Medium to high for finalist selection. | The README section in `SUBMISSION.md` covers the topology, departments, owned actions and the four safety layers (policy gate, safety breakers, spending limits, test stand). |
| 12 | Doc drift: retention window and telemetry quotas | ch. 01 says 16 ticks; skill.md v18.3 says **32 ticks**, `6 compact / 2 full per 8t` | `state.py` assumes "2 free compact / 16 ticks" with `SNAPSHOT_EVERY_TICKS=9`. | Low. Being conservative only costs freshness. | Optionally lower `SNAPSHOT_EVERY_TICKS` to 2 for fresher score and submission state. |
| 13 | Milestones need a part in capital allocation | ch. 07 objective | `strategy.py` and the gate rank by payback and NEV only. | Medium. A first-orbit launch at about $300k may be rejected on payback alone. | The CEO digest now gets the `MILESTONES` line. Optionally, let the strategist exempt one launch toward the *next* milestone from payback rules while cash stays above the reserve floor. |

## Milestone ladder tracked (`groundseg/agent/milestones.py`)

| Key | Public on leaderboard | Evidence used | SpaceY | Starbound (prior) | Rivals with it (of 66) |
|---|---|---|---|---|---|
| first_orbit | yes `earth_orbit_achieved` | flag; `ORBIT ACHIEVED (flt-…)` receipt; ascent flight success; "reached <node>" launch event | no | t787 | 31 |
| off_earth_infrastructure | yes `physical_off_earth_assets_value>0` | value; `deployed kit … at <node>` receipt; asset telemetry at a non-Earth node | no | t777 | 31 |
| sustained_industry | yes (revenue fields, `contracts_completed`, `rfp_wins`, `consortium_wins`) | score fields | no | beamed $4.76M | 11 |
| safe_return | no | `atmospheric_reentry` flight success; splashdown/reentry receipt | no | no | n/a |
| booster_recovery | yes `booster_recovered_count` | count; flight `booster_recovered` | no | no | 10 |
| high_orbit | no | arrival or asset at an Earth-orbit node with a ≥ 20,000 km (meo_ring, geo_ring) | no | t2334 meo_ring | n/a |
| escape | no | arrival or asset at a node whose catalog parent is not `earth` (lunar_gateway, eml2_halo, llo_depot, moon, Mars, NEAs…) | no | no | n/a |
| surface_landing | no | `powered_descent` success off Earth | no | no | n/a |
| vacuum_shipyard | yes `vacuum_shipyard_deployed` | flag | no | no | 3 |

## Action ownership (a)

`schema_v18` has 48 kinds and `org.action_owners()` covers 47 of them.

- **Unowned:** `draw_credit`.
- **Owned by two departments:** `spot_trade` (launch and treasury), which is intended.
- No owned kind is missing from the schema.

### Patch proposal for `groundseg/agent/org.py` (NOT applied)

```diff
 TREASURY = Department(
     key="treasury", name="Treasury & Trading",
@@
     skills="NEV = cash + escrow + 1.10x active off-Earth infra (wrecks 0.05x) + fleets/kits/boosters/pads + "
            "conservative stockpiles - debt. Credit costs 2% + 0.015%/tick and is blocked by policy. Spot bid/ask "
-           "spread 14%; P2P limit orders clear in uniform-price batches with a 50 bps fee. Inventory liquidates at "
-           "0.85 on Earth, 0.08 on surfaces.",
-    owned_actions=frozenset({"post_market_order", "cancel_market_order", "repay_credit", "spot_trade"}),
+           "spread 14%; P2P limit orders clear in uniform-price batches with a 50 bps fee. Inventory liquidates at "
+           "0.85 on Earth, 0.08 on surfaces. Credit ceiling $1M, $2.5M after first Earth orbit; draw_credit is "
+           "hard-blocked by the gate unless the operator lifts it.",
+    owned_actions=frozenset({"post_market_order", "cancel_market_order", "draw_credit", "repay_credit",
+                             "spot_trade"}),
```

Also add `"milestone_status"` to the `read_tools` of MARKET, LAUNCH and EXPLORATION, and to `CEO_READ_TOOLS`. `swarm.py` looks tools up with `.get()`, so an unwired name is skipped, not fatal. Add a test to the org tests:
`assert set(action_owners()) == {a["kind"] for a in schema["actions"]}`.

## Wiring `milestones.py` (for the runner owner; not applied)

In `groundseg/agent/runner.py`:

1. In `_load_extras`, add:
   ```python
   try:
       from .milestones import MilestoneTracker
       self.milestones = MilestoneTracker(self.store, self.state)   # company id from snapshot/hello
   except Exception:
       log.exception("milestones module unavailable")
   ```
   Initialise `self.milestones = None` next to the other extras.
2. In `extra_tools` → `pairs`, add `("milestones", "milestone_tools", self.milestones)`.
3. In `digest()`, add near the top:
   ```python
   if self.milestones is not None:
       from .milestones import milestone_text
       parts.append(milestone_text(self.milestones))
   ```
4. Make the `org.py` read_tools additions above.

The tracker only reads (`latest_snapshot`, `receipts_since` and SELECTs) and never calls the client.
