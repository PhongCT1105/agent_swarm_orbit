# Starbound capital desk

Run from the repository root with Python 3.10+. No extra packages are needed for this dashboard.

```bash
python3 -m intelligence --live
```

Paste the team token into the hidden prompt or set SPACERACE_API_TOKEN in the environment. Open [the local dashboard](http://127.0.0.1:8787). Stop with Ctrl+C. Keep this process on one team machine. The URL is local to that machine. This program cannot place orders.

- Use `python3 -m intelligence` for a standalone historical example from tick 1185.
- Add `--once` to print one private JSON report and exit. Do not commit that output.
- Live mode samples company identity, macro markets, leaderboard and service listings every 60 seconds after each refresh. It cannot call state snapshots, qualification or action routes. A failed refresh retains the last good report with a warning. Each source has its own tick.
- The browser polls local memory every five seconds. Reloading the page does not poll the simulator. The last 60 distinct samples feed each report. Private observations persist in .spacerace/intelligence.sqlite by account and market tick. Use a new --database path for a new match.
- Run `python3 -m unittest intelligence.test_agents strategy.test_evaluate` for offline checks. Include test_ground after installing requirements-ground.txt to exercise the recorder as well.

## Reading the decision

Five deterministic agents run in one Python process. They use explicit formulas and no model API. The market analyst tracks total sector output, saturation, company value changes and service prices. After five observations it compares a flat price with a half-step continuation of recent movements and selects the smaller recent absolute error. The next observation scores the stored prediction. This forecasts prices one sample ahead. It does not infer individual production from a company's score.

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
