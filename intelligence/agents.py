"""Independent rule-based analysts share observations and paired stress cases."""

from statistics import mean, median
from math import isfinite
from strategy.evaluate import price, worlds


def market_agent(history):
    current = history[-1]
    rows = []
    for key, m in current["markets"].items():
        samples = [
            (s["tick"], s["markets"][key]) for s in history if key in s["markets"]
        ]
        prices = [v["clearing_price_usd"] for _, v in samples]
        volumes = [v["tick_world_supply"] for _, v in samples]
        # Compare two one-observation-ahead models on the recent history.
        # Persist the selected prediction for independent evaluation on the next poll.
        old = [
            s.get("forecast", {}).get(key) for s in history[:-1] if key in s["markets"]
        ]
        errors = [abs(a - b) for a, b in zip(old, prices[1:]) if a is not None]

        def trend(i):
            return max(
                0,
                min(m["base_price_usd"], prices[i] + 0.5 * (prices[i] - prices[i - 1])),
            )

        use_trend = len(prices) >= 5 and sum(
            abs(trend(i) - prices[i + 1]) for i in range(1, len(prices) - 1)
        ) < sum(abs(prices[i] - prices[i + 1]) for i in range(1, len(prices) - 1))
        rows.append(
            dict(
                key=key,
                unit=m.get("unit_label", "unit"),
                prices=prices,
                supply=volumes[-1],
                growth=volumes[-1] - volumes[0] if len(samples) > 1 else None,
                saturation=volumes[-1] / m["demand_capacity"],
                prediction=trend(-1) if use_trend else prices[-1],
                model="Half trend" if use_trend else "Flat",
                error=mean(errors) if errors else None,
                previous=old[-1] if old else None,
            )
        )
    return rows


def simulate(p, market, remaining, case):
    pressure, wear_multiplier, draw = case
    cost = p["build"] + p["transport"]
    if draw < p["failure"]:
        return -cost, 0, None
    gross = 0
    net = -cost
    payback = 0 if cost == 0 else None
    life = remaining - p["delay"]
    wear = p["wear"] * wear_multiplier
    if market is None:
        # Services use fixed booking terms, independent of commodity clearing prices.
        rate = p["unit_price"] * p["output"]
        if wear == 0:
            from math import ceil

            length = max(0, life)
            margin = rate - p["maintenance"]
            if margin > 0 and cost > 0 and length * margin >= cost:
                payback = p["delay"] + ceil(cost / margin)
            return net + length * margin, length * rate, payback
    for t in range(life):
        health = 1 - wear * t
        if health <= 0.05:
            break
        quantity = p["output"] * health
        if market is None:
            income = quantity * p["unit_price"]
        else:
            rivals = market["tick_world_supply"] + market[
                "demand_capacity"
            ] * pressure * min(1, (p["delay"] + t + 1) / 500)
            income = quantity * price(market, rivals + quantity)
        gross += income
        net += income - p["maintenance"]
        if payback is None and net >= 0:
            payback = t + p["delay"] + 1
    if life > 0 and 1 - wear * life > 0.05:
        net += p.get("terminal_value", 0)
    return net, gross, payback


class Analyst:
    sector = None

    def propose(self, p, s, remaining, cases):
        row = {k: p[k] for k in ("name", "agent", "note", "verified")}
        keys = [
            "build",
            "transport",
            "wear",
            "output",
            "maintenance",
            "failure",
            "delay",
        ]
        if self.sector is None:
            keys.append("unit_price")
        if "terminal_value" in p:
            keys.append("terminal_value")
        if any(p.get(k) is None for k in keys):
            return dict(row, status="Missing inputs")
        if (
            any(not isfinite(p[k]) or p[k] < 0 for k in keys)
            or p["failure"] > 1
            or not isinstance(p["delay"], int)
        ):
            raise ValueError(p["name"])
        row["cost"] = p["build"] + p["transport"]
        if p["output"] == 0:
            return dict(row, status="No demand estimate")
        market = s["markets"][self.sector] if self.sector else None
        if market and "base_price" in p:
            if not isfinite(p["base_price"]) or p["base_price"] <= 0:
                raise ValueError("base_price")
            market = market | dict(base_price_usd=p["base_price"])
        runs = [simulate(p, market, remaining, c) for c in cases]
        gains = [v for v, _, _ in runs]
        paid = [t for _, _, t in runs if t is not None]
        return dict(
            row,
            status="Modeled",
            net=mean(gains),
            gross=mean(r[1] for r in runs),
            tail=mean(sorted(gains)[: len(gains) // 10]),
            loss=mean(x < 0 for x in gains),
            payback=median(paid) if paid else None,
            paid=len(paid) / len(runs),
            pressure=[mean(gains[i::3]) for i in range(3)],
        )


class Energy(Analyst):
    sector = "beamed_energy"


class Manufacturing(Analyst):
    sector = "zero_g_manufacturing"


class Infrastructure(Analyst):
    def propose(self, p, s, remaining, cases):
        row = super().propose(p, s, remaining, cases)
        row["offers"] = s.get("offers", [])
        row["utility"] = s.get("utility")
        return row


def risk_agent(rows, cash, reserve):
    eligible = []
    for r in rows:
        if r["status"] != "Modeled":
            continue
        if r["tail"] <= 0:
            r["status"] = "Downside loss"
        elif not r["verified"]:
            r["status"] = "Verify assumptions"
        elif cash is None or r["cost"] + reserve > cash:
            r["status"] = "Cash constraint"
        else:
            r["status"] = "Review candidate"
            eligible.append(r)
    return (
        max(eligible, key=lambda r: (r["tail"], r["net"]))["name"]
        if eligible
        else "Hold cash"
    )


def report(history, config):
    s = history[-1]
    remaining = config["end_tick"] - s["tick"]
    if remaining <= 0 or config["runs"] < 10 or config["reserve"] < 0:
        raise ValueError("Check horizon, reserve and run count")
    cases = list(worlds(config["runs"], config["seed"]))
    agents = {
        "Energy": Energy(),
        "Manufacturing": Manufacturing(),
        "Infrastructure": Infrastructure(),
    }
    rows = [agents[p["agent"]].propose(p, s, remaining, cases) for p in config["plans"]]
    pick = risk_agent(rows, s.get("cash"), config["reserve"])
    prior = {r["id"]: r["nev"] for r in history[0].get("leaders", [])}
    leaders = [
        r
        | dict(
            change=(
                r["nev"] - prior[r["id"]]
                if len(history) > 1 and r["id"] in prior
                else None
            )
        )
        for r in s.get("leaders", [])
    ]
    return dict(
        snapshot={
            k: v for k, v in s.items() if k not in ("markets", "leaders", "forecast")
        },
        start=history[0]["tick"],
        history=[
            dict(
                tick=x["tick"],
                nev=x.get("nev"),
                utility=x.get("utility"),
                fees=x.get("fees"),
                energy=x.get("energy"),
            )
            for x in history
        ],
        leaders=leaders[:5],
        markets=market_agent(history),
        plans=rows,
        pick=pick,
        runs=len(cases),
        remaining=remaining,
    )
