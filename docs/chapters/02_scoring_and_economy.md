# 2. Scoring, business models and market economics

## Net Economic Value (NEV)

The earlier technical research identified NEV as an in-game measure of company value, comprising cash, escrow, appraised infrastructure, spacecraft, reusable boosters, secondary pads and inventory, less debt. Operational off-Earth infrastructure reportedly receives a 1.10× appraisal factor, and infrastructure at or below 5% health a 0.05× factor. Verify the precise appraisal rules in the physics specification and live server. NEV is an important economic objective, but the official event emphasizes exploration and autonomy too. Do not assume NEV alone determines the winner.

Illustrative comparison (millions of simulated dollars):

| | Deep-space explorer | Orbital industry |
|---|---:|---:|
| Cash | 1 | 6 |
| Infrastructure | 1.5 | 4 |
| Fleet | 2 | 2 |
| Debt | -1 | -0.5 |
| Simplified NEV | 3.5 | 11.5 |

This is a hypothetical simplified appraisal, not actual standings. The point is to turn mission achievements into valuable sustainable operations rather than spending all capital on exploration.

## Earth export markets

The following nominal values were identified in the earlier research. Check live catalog, demand and settlement rules before making investment decisions.

| Market | Base price | Initial demand-capacity parameter reported earlier |
|---|---:|---:|
| Beamed solar power | $480/MWh | 115 |
| Orbital compute | $620/PFLOP-tick | 90 |
| Zero-gravity manufacturing (ZBLAN) | $175,000/t | 62 |
| Returned platinum-group metals | $105,000/t | 135 |

### Orbital computing

A nominal compute module was reported to produce 4.5 PFLOPs with 180 kW power demand. At the base price, 4.5 × $620 = $2,790 per productive tick before constraints. Four modules need 720 kW at nominal operation and produce up to $11,160/tick at base price. They also require sufficient electrical generation, storage, thermal rejection, connectivity, health and deployment capability.

An illustrative forecast for four modules operating 5,000 productive ticks at 65% utilization and 30% price reduction:

- Gross revenue per tick = 4 × 4.5 × 620 × 0.65 × 0.70 = $5,077.80.
- Gross revenue over 5,000 ticks = $25,389,000.
- Assuming an entirely hypothetical $2 million initial investment, gross revenue less investment is $23,389,000, with simple payback about 394 productive ticks (6.6 real minutes at 1×).

These figures exclude deployment time, operating costs, maintenance, transport, financing, price changes, and potential throughput restrictions. They are arithmetic illustrations, not predicted actual performance or verified catalog costs.

### Beamed solar energy

Reported beaming coupling coefficients: LEO 0.62; MEO/SSO 0.88; GEO 1.00. Higher orbital efficiency must be compared with cost of transport, time to revenue and sunlight availability. The right metric is return on total deployed capital, not merely electrical efficiency.

### Manufacturing and mining

Orbital manufacturing requires feedstock, industrial power and heat management, production, storage, and return logistics to settle exports. Mining adds prospecting, extraction, refining, local energy supply and transport. These may be lucrative but are harder to establish during a short hackathon.

### Player-to-player commerce

Explore permitted business opportunities such as software and blueprint licensing, launch services, pads, communications, fuel, logistics, utilities and infrastructure access. Sealed RFP bids and multi-company agreements can support specialization. An infrastructure supplier can earn revenue from other teams' expansion, subject to actual demand, legal in-game contracts and successful delivery.

## Market saturation

Earlier research identified the following illustrative application of the documented elastic-demand function:

`P(Q) = P_base / (1 + 0.65 × Q / Q_cap)`

| Global supply / capacity | Price as % of base | Compute price at $620 base |
|---:|---:|---:|
| 0% | 100% | $620.00 |
| 50% | 75.47% | $467.92 |
| 100% | 60.61% | $375.76 |
| 200% | 43.48% | $269.57 |
| 300% | 33.90% | $210.17 |
| 500% | 23.53% | $145.88 |

Supply changes with other teams' decisions. Use the real market feed rather than assuming initial prices persist. The effective capacity parameters, settlement periods and units must be checked in the official specification.

## Credit

Prior research reported a 2% origination fee and per-tick interest of 0.00015 (0.015%). Illustrative simple interest over 100, 1,000, 3,600 and 16,200 ticks is 1.5%, 15%, 54% and 243%, respectively, excluding the origination fee. Actual accrual and debt settlement must be verified. Avoid carrying debt unnecessarily and maintain a reserve for operations.

Sources: [Physics specification](https://mntnview-hack.durableintel.com/docs/physics), [Actions and market reference](https://mntnview-hack.durableintel.com/docs/actions), [Simulation overview](https://mntnview-hack.durableintel.com/sim).
