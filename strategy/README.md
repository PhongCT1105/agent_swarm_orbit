# Starbound investment strategy

**Hold cash before repeating the first solar mission.** A strong first tick tells us little about lifetime earnings. Test survival and installed cost before scaling. Compare every alternative with keeping the money until match end.

## Run in under a minute

From the repository root, use Python 3.10 or newer. The evaluator uses only the standard library, reads local data and has no connection to the action queue.

```bash
python3 strategy/evaluate.py
python3 -m unittest strategy.test_evaluate
# Optional local catalog from the ground recorder
python3 strategy/evaluate.py --catalog .spacerace/catalog.json --runs 3000 --seed 42
```

Check the printed snapshot tick. The bundled example is historical. Override the default 10,080-tick match horizon with --end-tick if the event changes. Copy scenarios.json and use --config to investigate alternatives.

## Evidence

[Mission records](../flight-ops/results/mission_timeline.csv) show $77,256.72 of company power revenue across ticks 752–829. The counter is repeated for each craft. Count it once per tick. [Flight operations](../flight-ops/README.md) recorded roughly $2,700 per tick for a healthy pair and about two percentage points of health loss per tick. The cause of wear remains uncertain.

The historical market snapshots give two observations, insufficient to estimate a reliable trend.

| Sector | Price at tick 689 | Price at tick 1185 | Supply / demand capacity at 1185 |
|---|---:|---:|---:|
| Power per MWh | $466.02 | $440.67 | 13.73% |
| Orbital compute per PFLOP-tick | $509.72 | $224.57 | 270.89% |
| Rare metals index per tonne | $105,000 | $105,000 | 0% |
| Zero-gravity manufacturing index per tonne | $175,000 | $175,000 | 0% |

Computing lost 56% of its unit price. For the two empty markets, establish a feasible supply chain and the actual commodity payout first. A high index price alone does not establish margins.

## Decision rule

Maximize the increase in final Net Economic Value (NEV), the simulator's score for cash, eligible assets and inventory less debt. The model compares one new project at a time with holding cash. It subtracts upfront and running costs, adds production revenue and credits any remaining eligible end value once. Costs common to every option cancel. The default ranking prioritizes the average of the worst 10% of scenarios, then the overall average. This is a conservative team preference, not an official scoring rule.

At each productive tick the clearing price is base price divided by (1 + 0.65 × total supply / demand capacity). Total supply includes the proposed project's own output. The model freezes demand capacity at the snapshot and linearly increases rival output over 500 ticks, then holds it constant. Slow, medium and fast growth add 0–25%, 25–100% and 100–300% of capacity respectively. Wear varies from 75% to 125% of the input rate. All projects face the same random draws. The groups have equal weight by design. Loss shares describe stress cases, not calibrated probabilities.

### Default results with seed 42

| Choice | Mean change in NEV | Worst 10% average | Loss share |
|---|---:|---:|---:|
| Hold cash | $0 | $0 | 0% |
| Repeat solar pair | −$626,563 | −$638,777 | 100% |
| Hypothetical lower wear | −$147,386 | −$295,082 | 90.0% |

The lower-wear pair averages −$81,654 under slow entry and −$229,453 under fast entry. At unchanged output, a cost below approximately $393,660 brings its modeled worst-decile average above zero. Verify both cost and durability before investing.

### Replace assumptions before acting

- The $688,742 proxy includes a $308,155 Heavy-1 build and $176,347 of fuel purchases from tick 695 plus two $102,120 kits from tick 711. Purchases may serve multiple missions. Replace this with actual incremental deployment cost including payload and consumed inventory.
- Full-health output of 5.625 MWh/tick is inferred from $2,700 divided by the $480 base price. Replace with measured delivered units. Output scales with health until the 5% cutoff. The lower-wear case assumes a tenfold improvement to 0.2 percentage points per tick without added cost. No such improvement has been demonstrated.
- Set delay in ticks, operating_cost in dollars per productive tick, failure_probability from 0 to 1 and terminal_value in eligible end dollars for a surviving project. These default to zero. No borrowing, automatic repairs, reinvestment or correlated outages are modeled.
- Use a snapshot excluding the proposed new output. Existing supply is treated as external. For expansion of an existing fleet, separately account for lower prices on its previous sales. Verify available cash and reserve essential expenses outside this model.

## How the agents should challenge each investment

| Role | Evidence to bring back | Decision impact |
|---|---|---|
| Expansion | Measured units, installed cost and time to first sale | Estimate lifetime receipts |
| Conservative | Cash reserve, avoided purchases and current asset values | Establish the hold alternative |
| Competitor | Changes in world supply and capacity over successive snapshots | Challenge the growth assumptions |
| Innovation | Feasible alternative, required materials and observed production | Enter a new project only with defensible inputs |
| Risk | Health history, outages, repair costs and failed deployments | Challenge useful life and downside |

See the [live dashboard](../intelligence/README.md) for automated rule-based analysis. These roles describe a review process. The executable implements the shared scenario evaluation. It does not launch autonomous agents. Before each decision, record the forecast, snapshot tick and assumptions. After 50 ticks compare predicted versus actual price, delivered units, health and net cash. Revise one assumption at a time and rerun on an unseen interval. Use local experiments first. No simulated purchases are needed to test the price formula.

## Sources

Durable Intelligence. (2026). [Space Race market mechanics and NEV, section 6](https://space-race.durableintel.com/docs/physics).

Durable Intelligence. (2026). [Market catalog](https://space-race.durableintel.com/v1/catalog) and [match configuration](https://space-race.durableintel.com/v1/event). Live endpoints change over time.
