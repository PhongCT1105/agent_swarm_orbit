# 7. ATLAS: proposed competitive strategy

ATLAS (Autonomous Space Economy Operating System) is our proposed architecture, not an organizer-provided product. The differentiator is a swarm that allocates capital intelligently, learns from verified experiments and runs infrastructure continuously. Instead of optimizing for the largest agent count, optimize meaningful milestone progress, resilience and risk-adjusted economic value.

## Strategy in one page

1. Build a reliable working baseline and demonstrate first orbit if feasible and aligned with judging.
2. Evaluate the earliest feasible revenue opportunities using real catalog values and demand.
3. Choose projects with a short path to positive cash flow; reserve liquidity for failures.
4. Reinvest only when marginal return remains attractive under competitive market conditions.
5. Operate equipment autonomously, with local safeguards and persistent workflows.
6. Expand mission scope and commerce when supported by capital and verified capability.

Alternative strategies such as Earth-based software licensing or trading may be valid and should not be dismissed simply because they do not require an immediate launch. Confirm judging priorities before choosing them as the main path.

## Business candidates (preliminary, not measured)

| Strategy | Revenue potential | Complexity | Risk |
|---|---|---|---|
| Orbital computing | Very high | Medium | Medium |
| Solar energy | Very high | Medium | Medium |
| Software licensing | Variable | Low–medium | Low |
| Communications infrastructure | Medium–high | Medium | Medium |
| Launch infrastructure | Medium | Low–medium | Low–medium |
| Fuel depots | High | High | Medium |
| Zero-gravity manufacturing | Very high | High | High |
| Lunar mining | High | Very high | High |
| Mars expansion | Uncertain | Very high | Very high |

These are qualitative hypotheses only. They should be reordered when costs, launch capacity, power balance, demand and remaining time become known. Computing may be saturated by other teams; energy may need substantial transport and equipment. Do not hard-code either as the winning strategy.

## Internal capital market

Have market, engineering and logistics agents independently submit structured projects. Each proposal includes dependencies, capital required, time to deployment, expected cash flow and NEV change, failure probabilities, salvage value, capacity, downside exposure and evidence references. A deterministic allocator selects a feasible portfolio rather than letting a manager LLM spend funds based on prose.

Proposed objective: maximize expected final NEV minus a risk penalty, subject to a cash reserve, verified asset availability, transport capacity, time, operational constraints and contractual obligations. Include a milestone component when the scoring rubric is known. Use a small enumerator or knapsack/constraint solver rather than an overly ambitious optimizer.

```text
Market / Engineering / Mission agents
                |
          Proposal pool
                |
  Feasibility + portfolio optimizer
                |
      Reserved budget + DAG tasks
                |
       Durable execution service
                |
      Telemetry + realized results
                |
       Verified experience archive
                +----> future proposals
```

## Six differentiated techniques

### Parallel candidate search

Ask workers to explore independent candidates with explicit assumptions. Evaluate them with permitted local models and official qualification results rather than LLM votes. Use beam search or numerical optimization only where the action space and evaluation cost justify it.

### Verified collective memory

Store successful designs and failed experiments keyed by input version, design hash, environmental conditions, evidence and result. Avoid repeating known failed candidates under identical conditions. A successful procedure is reusable only when its preconditions remain true.

### Dynamic worker allocation

Increase worker capacity around the current bottleneck (integration, engineering, economics or recovery). A bounded async priority queue is enough for an MVP. Do not build a distributed platform from scratch if it delays actual progress.

### Receding-horizon planning

Compute a short future plan, execute the next verified action, reconcile new state, and revise. If market prices fall or a prerequisite fails, stop committing to stale projects. Use deterministic numerical tools for repetitive calculations rather than paying LLM latency every tick.

### Economic compounding

Deploy productive capacity early; use profits to fund further capacity when it still has attractive marginal returns. Account for diminishing demand, deployment lead times, operating cost, failure and capital lockup. Compounding is a possibility, not guaranteed exponential growth.

### Adaptive market intelligence

Monitor macro demand, orders, public service listings and RFPs. Forecast marginal revenue at the supply level your next project would create. Consider specialization and permitted cooperation with other companies. Do not manipulate the service or access unauthorized data.

## Candidate prioritization

An illustrative heuristic is `(success_probability × expected_incremental_value − risk_penalty) / (time + weighted_cost + epsilon)`. Normalize units, ensure costs are not double-counted, and compare complete portfolios when projects share assets. Use conservative estimates until measured evidence becomes available.

## Evaluation

If authorized, compare a baseline single-agent or fixed-policy system with adaptive scheduling, search and verified memory. Track actual time to first milestone, NEV trajectory, realized revenue, deployment success, failed/duplicate action rate, recovery time, token cost, and asset uptime. Record the environment and time window for each run. Do not claim hypothetical ablation scores or benchmark results as measured data.

## Algorithms and priorities

| Method | Priority |
|---|---|
| Priority queues, dependency DAGs, state machines | Very high |
| Simple portfolio/linear optimization | High |
| Receding-horizon planning and beam search | High if useful |
| Constraint programming, numerical optimization | Conditional on problem |
| Evolutionary search and bandits | Optional |
| Monte Carlo tree search | Only with suitable fast rollouts |
| Training RL models or fine-tuning from scratch | Low given time budget |

The strategic goal is to convert successful engineering into sustainable autonomous operations, not just create an impressive agent architecture.
