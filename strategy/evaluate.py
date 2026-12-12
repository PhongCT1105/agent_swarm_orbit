"""Offline Starbound decision support. Only reads local files."""

import argparse
import csv
import json
import math
import random
from pathlib import Path
from statistics import mean

HERE = Path(__file__).resolve().parent


def price(market, supply):
    return market["base_price_usd"] / (1 + 0.65 * supply / market["demand_capacity"])


def audit(path):
    # Company counters repeat once per craft. Deduplicate before differencing.
    ticks = {}
    for row in csv.DictReader(path.read_text().splitlines()):
        ticks[int(row["tick"])] = float(row["cumulative_beam_revenue_usd"])
    start, end = min(ticks), max(ticks)
    return start, end, ticks[end] - ticks[start]


def worlds(count, seed):
    rng = random.Random(seed)
    for i in range(count):
        # Additional rival production as a fraction of demand after 500 ticks.
        crowd = rng.uniform(*[(0, 0.25), (0.25, 1), (1, 3)][i % 3])
        yield crowd, rng.uniform(0.75, 1.25), rng.random()


def score(p, m, remaining, world):
    crowd, wear_factor, draw = world
    balance = -p["cost"]
    if draw < p.get("failure_probability", 0):
        return balance
    wear = p["wear"] * wear_factor
    life = remaining - p["delay"]
    for age in range(life):
        health = 1 - age * wear
        if health <= 0.05:
            break
        rivals = m["tick_world_supply"] + m["demand_capacity"] * crowd * min(
            1, (p["delay"] + age + 1) / 500
        )
        output = p["output"] * health
        balance += output * price(m, rivals + output) - p["operating_cost"]
    if life > 0 and 1 - life * wear > 0.05:
        balance += p["terminal_value"]
    return balance


def evaluate(config, count=3000, seed=42):
    remaining = config["end_tick"] - config["tick"]
    if remaining <= 0 or count < 3:
        raise ValueError("Need positive remaining ticks and at least three scenarios")
    cases = list(worlds(count, seed))
    rows = [("Hold cash", 0, 0, 0, 0, 0, 0)]
    for p in config["projects"]:
        m = config["markets"][p["sector"]]
        for key in (
            "cost",
            "delay",
            "wear",
            "output",
            "operating_cost",
            "terminal_value",
        ):
            if not math.isfinite(p[key]) or p[key] < 0:
                raise ValueError(key)
        if (
            not isinstance(p["delay"], int)
            or not 0 <= p.get("failure_probability", 0) <= 1
        ):
            raise ValueError("delay or failure probability")
        values = [score(p, m, remaining, w) for w in cases]
        tail = sorted(values)[: max(1, count // 10)]
        rows.append(
            (
                p["name"],
                mean(tail),
                mean(values),
                sum(v < 0 for v in values) / count,
                *[mean(values[i::3]) for i in range(3)],
            )
        )
    return sorted(rows, key=lambda row: (row[1], row[2]), reverse=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=HERE / "scenarios.json")
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--end-tick", type=int)
    parser.add_argument("--runs", type=int, default=3000)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text())
    if args.catalog:
        cat = json.loads(args.catalog.read_text())
        cfg.update(tick=cat["tick"], markets=cat["macro_economy"]["sectors"])
    if args.end_tick is not None:
        cfg["end_tick"] = args.end_tick
    timeline = HERE.parent / "flight-ops/results/mission_timeline.csv"
    if timeline.exists():
        a, b, total = audit(timeline)
        print(f"Recorded beam revenue, ticks {a}–{b} = ${total:,.2f}")
    print(
        f"Offline snapshot {cfg['tick']} to {cfg['end_tick']} | {args.runs} hypothetical futures per project"
    )
    for name, m in cfg["markets"].items():
        print(f"{name}  ${price(m,m['tick_world_supply']):,.2f}/unit")
    print(
        "Incremental end value vs cash | worst 10% mean | mean | loss share | slow / medium / fast rival growth"
    )
    for name, tail, avg, loss, slow, medium, fast in evaluate(
        cfg, args.runs, args.seed
    ):
        print(
            f"{name} | ${tail:,.0f} | ${avg:,.0f} | {loss:.1%} | ${slow:,.0f} / ${medium:,.0f} / ${fast:,.0f}"
        )
    print(
        "Stress tests only. Unverified projects need measured costs and survival before deployment."
    )


if __name__ == "__main__":
    main()
