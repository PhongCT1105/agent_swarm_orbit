# Finance & economy gap report

Sources: `data/docs/skill.md` (cached official SKILL), `docs/chapters/02,05,07`, `docs/FULL_GUIDE.md`, `tests/fixtures/schema_v18.json`, cached `/v1/market/macro` + `/v1/catalog`. Empirical fits came from read-only backups of `data/groundseg.sqlite3` (co-36931) and `data/spacey.sqlite3` (co-38349). The backups were deleted afterwards.

## Measured facts (zero residual against server data)
- **NEV** = cash + escrowed_cash + fleet_value + infrastructure_value + earth_pads_and_boosters_value + inventory_value - credit_debt. The residual was 0.00 at all 515 recorded leaderboard rows.
- **Appraisal:**
  - fleet (any propulsion) = 0.8 x cost_basis x health
  - infrastructure off Earth = 0.8 x 1.10 x cost_basis x health
  - kits = 0.8 x cost_basis
  - wreck = 0.05x
  - 0.8 is the catalog `salvage_value_factor`.
  - The home pad is worth $0: idle companies sit at $4,159,271 = $4M + 0.8 x Starter Lifter.
- **Demand:** P = base/(1+0.65 Q/Q_cap(t)), with Q_cap(t) = Q0(1 + g t/10080). g = 0.40 (beamed), 0.42 (compute), 2.6 (zero-g), 2.2 (rare metals). This is exact against macro at t1164 and t3010.
- **Beamed energy:** MWh/tick per 420 kW transmitter at health 1 is LEO 1.47, SSO 1.61, MEO 2.71. Output is linear in health. GEO is unmeasured.
- **Spot buys:** cost = mid x 1.07 x regional multiplier x exp AMM. The receipt check matched: 348 t LOX at $155/t, then the next 348 t at $170/t = e^(0.00026 x 348).
- **Builds:** cost = import_cost x manufacturing_cost_mult. Receipt: a kit at Wallops cost $99,900 = 111,000 x 0.90.

| Rule | Doc source | Our status (before) | Score impact | Fix |
|---|---|---|---|---|
| NEV formula and components | skill.md section 4 "Active-Infrastructure Wealth"; leaderboard row | partial: digest shows NEV only; strategy.py ROI is cash-based | high: capex ROI judged on cash ignores the 0.8/0.88 appraisal and the wear decay | `finance.nev_breakdown` (done) |
| Every Earth-built $ = $0.80 NEV; off-Earth infra 0.88 x health; launch spend sunk | fitted | missing | high: explains the drop from $4.16M to $4.08M NEV | in `nev_breakdown` levers and `project_economics` (done) |
| Wreck 0.05x, appraisal proportional to health | skill.md, fitted | partial (org.py OPS skill text only) | high: SunSats at 2.5%/tick wear lost ~$753k | `appraisal_decay_per_tick` in `nev_breakdown` (done) |
| tools.economics net = rev - capex | n/a | wrong: no appraisal, no launch sunk cost, no end-of-match valuation | medium | `project_economics` (done; old tool kept) |
| Saturation price and Q_cap growth | skill.md, macro | partial: formula only in MARKET skill text | medium: marginal revenue and cannibalisation ignored | `estimate_beamed_revenue` (done) |
| Beamed revenue model | skill.md (coupling) plus data | missing | high: the main revenue path | measured MWh table (done) |
| Orbital compute revenue | skill.md (180 kW, 4.5 PFLOP, bandwidth cap) | missing | medium: sector saturation is 3.9, price $176 vs $620 base | not done |
| Credit 2% fee + 0.015%/tick; $1M/$2.5M ceiling | skill.md section 2 | partial: blocked in gate, no economics | medium: $500k held from t3000 to end costs about $956k compound | `financing_options` (done; never draws) |
| spot_trade cost = mid only | skill.md section 4.4 | wrong: about 8% low (no 1.07 ask, AMM, region) | gate under-reserves fuel buys | costs.py (fixed) |
| build_assembly mfg mult, +8% insured, local fab = $0 | skill.md, schema | partial: ignored mult and insurance; local fab charged import cost | false blocks and overruns | costs.py (fixed) |
| build_earth_pad $650k (+$250k dish) | skill.md section 5 | wrong: $1M flat | over-blocks pad expansion | costs.py (fixed) |
| post_market_order 50 bps fee | skill.md, schema | missing | small | costs.py (fixed) |
| repay_credit cash out; draw_credit 2% fee | skill.md | missing ($0) | reserve floor not protected | costs.py (fixed) |
| earth_surface_transfer $0.08/t-km | skill.md section 5 | missing ($0) | up to ~$160k per transfer was invisible to the gate | costs.py (fixed, great-circle) |
| subscribe_power_grid, consortium sponsor_bounty | schema | missing ($0) | recurring and escrowed spend invisible | costs.py (fixed: 40-tick horizon; bounty) |
| repair_assembly Earth pad rate | skill.md: "cash pad rate on Earth" is undocumented | unknown ($25k flat kept) | low | open |
| launch.py plan_launch fuel cost uses mid | skill.md | wrong (not my file) | its est_cost is ~8% low | use `costs.spot_buy_cost` |
| runner `_cost_context` omits hubs, spaceports, home | n/a | partial | regional and hub pricing unused live | use `CostContext.from_catalog(cat, snap)` |
| RFP payout and bond, P2P escrow, pad tariffs | skill.md, schema | partial: 10% bond, escrow in costs; no payout or default model | low now (rfp_wins 0) | open |
| Inventory valuation (Earth stock about 0.36x cost; liquidation 0.85/0.08) | catalog economy | missing | buying fuel early costs NEV | open |
