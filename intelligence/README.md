# Starbound capital desk

Run from the repository root with Python 3.10+. No extra packages are needed for this dashboard.

```bash
python3 -m intelligence --live
```

Paste the team token into the hidden prompt or set SPACERACE_API_TOKEN in the environment. Open [the local dashboard](http://127.0.0.1:8787). Stop with Ctrl+C. Keep this process on one team machine. The URL is local to that machine. This program cannot place orders.

- Use `python3 -m intelligence` for a standalone historical example from tick 1185.
- Add `--once` to print one private JSON report and exit. Do not commit that output.
- Live mode samples company identity, macro markets, leaderboard, service listings and the free retained company stream every 15 seconds after each refresh. It cannot call state snapshots, qualification or action routes. A failed refresh retains the last good report with a warning. Each source has its own tick.
- The browser polls local memory every five seconds. Reloading the page does not poll the simulator. The last 60 distinct samples feed each report. Private observations persist in .spacerace/intelligence.sqlite by account and market tick. Use a new --database path for a new match.
- Run `python3 -m unittest intelligence.test_agents intelligence.test_maintenance strategy.test_evaluate` for offline checks. Include test_ground after installing requirements-ground.txt to exercise the recorder as well.

## Reading the decision

Six deterministic agents run in one Python process. They use explicit formulas and no model API. The market analyst tracks total sector output, saturation, company value changes and service prices. After five observations it compares a flat price with a half-step continuation of recent movements and selects the smaller recent absolute error. The next observation scores the stored prediction. This forecasts prices one sample ahead. It does not infer individual production from a company's score.

Infrastructure uses bookings per tick times realized net unit price. An advertised pad rental does not establish transport or sales. The leaderboard utility counter can include several services. Energy uses delivered MWh. Manufacturing uses saleable tonnes. The latter two use the official market price curve with the project's own additional output. The short forecast is a diagnostic. Investment tests stress future competition independently.

Risk compares each candidate with holding cash. It ranks positive worst-decile means first, then average incremental final net economic value. A candidate also needs verified inputs and enough initial cash after the configured reserve. The score is an estimate of incremental cash plus surviving terminal value. It omits interactions with existing production, changes in debt and mid-project liquidity. Payback is the first cumulative cash break-even among cases that reach it. It excludes terminal value. A profitable project can still have negative cash flow later.

## Change the hypotheses

Copy plans.json to an ignored local path and pass --config .spacerace/plans.json. Restart after changes. End tick 10080, a $25,000 cash reserve, 600 cases and seed 42 are configurable assumptions.

- build includes payload and hardware. transport includes launcher and fuel or a confirmed delivery quote. Do not count both. maintenance is dollars per productive tick. delay is whole ticks. failure is probability of losing upfront capital before operation. wear is health fraction lost per tick. Optional terminal_value is eligible end value if still active.
- output is full-health sales per tick. Infrastructure also needs unit_price. Manufacturing accepts base_price for a product-specific payout in place of the sector index. Unknown costs are null. Set verified to true only for substantiated inputs. The repeat purchase baseline uses historical receipts and optimistic zero overhead to screen a repeat even under favorable assumptions.
- The [purchase log](../flight-ops/results/mission_events.jsonl) records $308,155 for Heavy-1, $176,347 fuel purchases and two $102,120 kits. The $688,742 proxy excludes rescue. The [timeline](../flight-ops/results/mission_timeline.csv) supports approximate 0.02 wear. The 0.002 pilot wear, $74,100 ride, 10% failure, five-tick delay and $100 operating cost are illustrative. No carrier has been established. Compare [historical scenario assumptions](../strategy/README.md).
- Each project faces the same three rival growth bands and wear variation. Loss shares describe these scenarios only. Long-run demand capacity is frozen. No model of changes in orbital conditions is implied. A different orbit needs its own measured wear and transfer cost.
- The panel tracks cumulative downlink charges. Increases cannot identify the client responsible. Audit other clients for metered polling if fees rise.

Official sources include the [pricing and scoring specification](https://space-race.durableintel.com/docs/physics) and [stream and metering rules](https://space-race.durableintel.com/docs/protocol).

## Fleet maintenance

The maintenance analyst runs automatically in live mode. It never sends commands. It reads only retained stream packets, not metered snapshots. At startup the server can replay just 16 ticks. Each refresh reads up to 1,000 retained packets and keeps selected health samples and repair fields. Duplicate receipts count once by sequence within the same stream epoch. Some servers omit the epoch. Start a new database after a match reset. This dashboard supplements the persistent recorder and can miss incidents during disconnects.

- Health loss is the average of at least three observed downward steps smaller than ten percentage points, excluding gains and large shocks. Time to 5% assumes no more repairs. Stock demand assumes all observed active units with measurable wear get repaired. These rates can miss newly arrived assets. No pulses or a missing unit do not establish destruction.
- Successful repair receipts can omit avionics. The parts rate uses actual receipts over up to 59 consecutive tick intervals. Stock levels come from failed repair messages or a local observation. A dash means unknown. Historical shortage and failure alerts cover the last 60 ticks of available samples. They are not necessarily unresolved. Stock runway subtracts elapsed ticks from the last observed tonnes divided by current estimated usage. It assumes no new deliveries or inventory transfers.
- Copy intelligence/maintenance.json to .spacerace/maintenance.json and use `python3 -m intelligence --live --maintenance .spacerace/maintenance.json`. Set producers to actual revenue-generating labels. A local stock entry looks like `"stock":{"leo_freeflyer":{"tick":1234,"parts":12,"avionics":1}}`. Replace with your measured values. It expires after 60 ticks. Restart after editing.
- The repair experiment uses a single unit over 100 ticks or the time remaining, whichever is shorter. Each threshold restores up to 25 health points once per tick before revenue. The model ignores thermal spikes, service bottlenecks, terminal appraisal and unavailable resources. It compares cash from running to failure, recurring repairs and an optional delivered replacement with delay. Replacement net stays blank without a delivered quote. Irreparable units have no repair recommendation. The supply ceiling is the maximum total materials plus delivery spend for the best threshold to match running without repairs, after service fees.
- Starting assumptions are $850 per full-health producer per tick, 2.5 percentage points of wear per tick for the reference case, 0.78 t parts and 0.15 t avionics per 25 points. The fixer has higher requirements. The $3,323/t and $28,568/t inputs are historical Earth reference prices before delivery, not orbital quotes. Change them to actual landed costs. The 10-tick warning lead is illustrative. The experiment does not certify a feasible repair.
- Rank cases extrapolate user-specified net value growth per tick through the configured end. Rival values stay fixed and ties go to rivals. The top-ten threshold is a break-even rate, not a forecast.
