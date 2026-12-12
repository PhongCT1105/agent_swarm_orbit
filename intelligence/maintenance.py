"""Fleet economics from free stream frames. Never infers stock from inventory value."""

import re
from math import ceil, isfinite
from statistics import mean

STOCK = re.compile(
    r"at '([^']+)' requires ([\d.]+)t structural_parts \(have ([\d.]+)t\) \+ ([\d.]+)t avionics \(have ([\d.]+)t\)"
)
FIX = re.compile(r"robotic repair restored (\S+) .*?\(\+([\d.]+)%.*?([\d.]+)t parts")
LOST = re.compile(r"(\S+) suffered catastrophic structural failure")


def observe(page, account):
    if page["company_id"] != account:
        raise ValueError("Company mismatch")
    pulses = {}
    receipts = {}
    for p in page["packets"]:
        if p["kind"] == "telemetry_pulse":
            pulses[p["tick"]] = p["data"]
        elif p["kind"] == "action_receipt":
            receipts[p["seq"]] = p
    ticks = sorted(pulses)
    observations = []
    for tick in ticks:
        units = [
            dict(
                id=x["assembly_id"],
                node=x["node_id"],
                name=x["label"],
                health=x["health"],
            )
            for x in pulses[tick]["assemblies"]
        ]
        observations.append(
            dict(tick=tick, units=units, power=pulses[tick]["beamed_power_revenue_usd"])
        )
    events = []
    for seq, p in sorted(receipts.items()):
        msg = p["data"].get("summary", "")
        event = dict(tick=p["tick"], seq=seq)
        if m := STOCK.search(msg):
            node, r, a, v, b = m.groups()
            events.append(
                event
                | dict(
                    kind="stock",
                    node=node,
                    parts=float(a),
                    avionics=float(b),
                    need_parts=float(r),
                    need_avionics=float(v),
                )
            )
        elif m := LOST.search(msg):
            events.append(event | dict(kind="lost", id=m[1]))
        elif "robotic repair" in msg and "kWh power (have" in msg:
            events.append(event | dict(kind="power"))
        elif m := FIX.search(msg):
            av = re.search(r"([\d.]+)t avionics", msg)
            events.append(
                event
                | dict(
                    kind="repair",
                    id=m[1],
                    parts=float(m[3]),
                    gain=float(m[2]) / 100,
                    avionics=float(av[1]) if av else None,
                )
            )
    return dict(
        epoch=page.get("stream_epoch"),
        ticks=observations,
        events=events,
        truncated=page["has_more"],
        tick=page["current_tick"],
    )


def policy(health, wear, trigger, horizon, cfg, delay=0):
    """One productive unit. Repair in increments up to 25 points once per tick."""
    gross = parts = avionics = 0
    count = 0
    for _ in range(max(0, horizon - delay)):
        if health <= 0.05:
            break
        if trigger and health <= trigger:
            gain = min(0.25, 1 - health)
            parts += gain * cfg["parts_per_point"] * 100
            avionics += gain * cfg["avionics_per_point"] * 100
            count += 1
            health += gain
        gross += health * cfg["income_at_full_health"]
        health = round(health - wear, 10)
    cost = (
        parts * cfg["parts_delivered"]
        + avionics * cfg["avionics_delivered"]
        + count * cfg["service_fee"]
    )
    return dict(
        trigger=trigger,
        net=gross - cost,
        gross=gross,
        parts=parts,
        avionics=avionics,
        count=count,
    )


def compare(health, wear, horizon, cfg):
    if health <= 0.05:
        return dict(action="No field repair")
    if not wear:
        return dict(action="Measure wear")
    base = policy(health, wear, 0, horizon, cfg)
    choices = [policy(health, wear, t, horizon, cfg) for t in cfg["thresholds"]]
    best = max(choices, key=lambda x: x["net"])
    replacement = None
    if cfg.get("replacement_delivered") is not None:
        replacement = (
            max(
                policy(1, wear, t, horizon, cfg, cfg["replacement_delay"])["net"]
                for t in [0] + cfg["thresholds"]
            )
            - cfg["replacement_delivered"]
        )
    action = "Run without repair"
    if best["net"] > base["net"]:
        action = "Repair"
    if replacement is not None and replacement > max(best["net"], base["net"]):
        action = "Replace"
    return dict(
        action=action,
        baseline=base["net"],
        replacement=replacement,
        best=best,
        policies=choices,
        premium=max(0, best["net"] - base["net"]),
        ceiling=max(
            0, best["gross"] - base["net"] - best["count"] * cfg["service_fee"]
        ),
    )


def maintenance(history, cfg, end):
    s = history[-1]
    w = s.get("window")
    if not w:
        return dict(status="No live stream", units=[], alerts=[], ranks=[], stocks=[])
    for key in (
        "parts_per_point",
        "avionics_per_point",
        "parts_delivered",
        "avionics_delivered",
        "service_fee",
        "income_at_full_health",
        "replacement_delivered",
    ):
        x = cfg.get(key)
        if x is not None and (not isfinite(x) or x < 0):
            raise ValueError(key)
    if (
        not 0 < cfg["reference_wear"] < 1
        or not cfg["thresholds"]
        or any(not 0.05 < t < 1 for t in cfg["thresholds"])
    ):
        raise ValueError("thresholds")
    horizon = min(end - s["tick"], cfg["horizon"])
    if horizon <= 0 or cfg["replacement_delay"] < 0:
        raise ValueError("horizon")
    windows = [
        x["window"]
        for x in history
        if x.get("window") and x["window"]["epoch"] == w["epoch"]
    ]
    events = {e["seq"]: e for v in windows for e in v["events"]}
    ticks = {x["tick"]: x for v in windows for x in v["ticks"]}
    latest = max(ticks, default=None)
    current = ticks[latest]["units"] if latest is not None and w["ticks"] else []
    start = latest
    while start is not None and start - 1 in ticks and latest - start < 59:
        start -= 1
    span = latest - start if latest is not None else 0
    fresh = [e for e in events.values() if e["tick"] > w["tick"] - 60]
    alerts = []
    lost = {e["id"] for e in fresh if e["kind"] == "lost"}
    if lost:
        alerts.append(
            f"{len(lost)} distinct irreparable assets reported in the last 60 ticks"
        )
    if any(e["kind"] == "power" for e in fresh):
        alerts.append("Insufficient repair power reported in the last 60 ticks")
    if w["truncated"] or latest != w["tick"]:
        alerts.append("Partial or delayed stream. Verify before acting.")
    if latest is not None and any(t < start for t in ticks) and span < 59:
        alerts.append("Sampling gap. Rates use only contiguous pulses.")
    rates = {}
    units = []
    for u in current:
        series = []
        for t in range(latest, start - 1, -1):
            item = next(
                (
                    x
                    for x in ticks[t]["units"]
                    if x["id"] == u["id"] and x["node"] == u["node"]
                ),
                None,
            )
            if not item:
                break
            series.append(item["health"])
        drops = [b - a for a, b in zip(series, series[1:]) if b > a and b - a < 0.1]
        wear = mean(drops) if len(drops) >= 3 else None
        active = u["health"] > 0.05 and u["id"] not in lost
        if active and wear:
            r = rates.setdefault(u["node"], [0, 0])
            r[0] += wear * 100 * cfg["parts_per_point"]
            r[1] += wear * 100 * cfg["avionics_per_point"]
        eta = ceil((u["health"] - 0.05) / wear) if active and wear else None
        if eta is not None and eta <= cfg["lead_ticks"]:
            alerts.append(f"{u['name']} may reach 5% before resupply")
        model = (
            compare(u["health"] if active else 0, wear, horizon, cfg)
            if u["name"] in cfg["producers"]
            else dict(action="Support or unclassified" if active else "No field repair")
        )
        units.append(u | dict(wear=wear, eta=eta, model=model))
    stocks = []
    for node in sorted(
        {u["node"] for u in current}
        | {e["node"] for e in fresh if e["kind"] == "stock"}
    ):
        records = [e for e in fresh if e.get("node") == node]
        stamp = max((e["tick"] for e in records), default=None)
        batch = [e for e in records if e["tick"] == stamp]
        manual = cfg.get("stock", {}).get(node)
        if (
            manual
            and w["tick"] - 60 < manual["tick"] <= w["tick"]
            and (stamp is None or manual["tick"] > stamp)
        ):
            stamp = manual["tick"]
            batch = [manual]
        row = dict(node=node, tick=stamp)
        for i, k in enumerate(("parts", "avionics")):
            demand = rates.get(node, [0, 0])[i]
            have = min((x[k] for x in batch), default=None)
            need = max((x.get("need_" + k, 0) for x in batch), default=0)
            runway = (
                max(0, have / demand - (w["tick"] - stamp))
                if have is not None and demand
                else None
            )
            if have is not None and have < need:
                alerts.append(
                    f"{node} · tick {stamp} · {k} {have:g} t available vs {need:g} t needed for one repair"
                )
            elif runway is not None and runway <= cfg["lead_ticks"]:
                alerts.append(f"{node} · {k} may run out before resupply")
            row[k] = dict(have=have, rate=demand or None, runway=runway)
        stocks.append(row)
    recent = [
        e
        for e in events.values()
        if e["kind"] == "repair" and span and start < e["tick"] <= latest
    ]
    observed = (
        sum(e["parts"] for e in recent) / span if span and not w["truncated"] else None
    )
    income = (ticks[latest]["power"] - ticks[start]["power"]) / span if span else None
    ranks = []
    if s.get("nev") is not None:
        rivals = [r["nev"] for r in s["leaders"] if r["id"] != s["account"]]
        for growth in cfg["net_growth_cases"]:
            value = s["nev"] + growth * (end - s["tick"])
            ranks.append(
                dict(
                    growth=growth, value=value, rank=1 + sum(v >= value for v in rivals)
                )
            )
    reference = [
        policy(1, cfg["reference_wear"], t, horizon, cfg)
        for t in [0] + cfg["thresholds"]
    ]
    return dict(
        reference=reference,
        reference_wear=cfg["reference_wear"],
        stream_tick=w["tick"],
        status=(
            "Check incidents"
            if alerts
            else "Monitoring" if current else "No visible assets"
        ),
        alerts=alerts,
        stocks=stocks,
        units=units,
        ranks=ranks,
        span=span,
        observed=observed,
        income=income,
        horizon=horizon,
        minimum_top10=(
            max(0, (sorted(rivals, reverse=True)[9] - s["nev"]) / (end - s["tick"]))
            if ranks and len(rivals) >= 10
            else None
        ),
    )
