"""Strategy review: the organization inspecting its own records.

``ops_review`` is a deterministic diagnosis built from the local store (telemetry, receipts, outbox,
proposals, LLM usage): accelerating wear and its thermal cause, scarce repair inputs, controllers fighting
over the same asset, recurring failures, idle hardware, income trend and the scale-up economics.
The Strategy Review department reads it on a fixed cadence and maintains the company's STANDING PRIORITIES
(shown at the top of every department's digest) so strategy updates itself as the match evolves.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from typing import Any, Callable, Dict, List, Optional

PRIORITIES_KEY = "agent_standing_priorities"
MAX_PRIORITIES = 6


def _pulses(store, limit: int = 600) -> List[tuple]:
    rows = store.conn.execute("SELECT tick, data FROM packets WHERE kind='telemetry_pulse' ORDER BY rowid DESC "
                              "LIMIT ?", (limit,)).fetchall()
    seen, out = set(), []
    for r in rows:
        if r["tick"] in seen:
            continue
        seen.add(r["tick"])
        try:
            out.append((r["tick"], json.loads(r["data"])))
        except Exception:
            continue
    return sorted(out, key=lambda x: x[0])


def _wear_findings(pulses: List[tuple]) -> List[dict]:
    """Per asset: wear per tick over the last 30 ticks vs the 30 before, with bus temperature trend."""
    series: Dict[str, List[tuple]] = defaultdict(list)
    for t, d in pulses:
        for a in d.get("assemblies") or []:
            if a.get("health") is not None:
                series[a["assembly_id"]].append((t, a["health"], a.get("bus_temp_k"), a.get("label"),
                                                 a.get("node_id")))
    live = {a.get("assembly_id") for a in (pulses[-1][1].get("assemblies") or [])} if pulses else set()
    out = []
    for aid, s in series.items():
        if len(s) < 4 or aid not in live:
            continue
        t_now = s[-1][0]

        def at(tt):
            return min(s, key=lambda x: abs(x[0] - tt))
        a0, a1, a2 = at(t_now - 60), at(t_now - 30), s[-1]

        def rate(p, q):
            dt = q[0] - p[0]
            return max(0.0, (p[1] - q[1]) / dt) if dt > 0 else 0.0
        recent, before = rate(a1, a2), rate(a0, a1)
        temp, temp_then = a2[2], a1[2]
        f = {"assembly_id": aid, "label": a2[3], "node": a2[4], "health": a2[1],
             "wear_per_tick_recent": round(recent, 5), "wear_per_tick_before": round(before, 5),
             "bus_temp_k": temp, "temp_change_30t": round((temp or 0) - (temp_then or 0), 1)}
        flags = []
        if recent > 0.002:
            flags.append("FAST_WEAR")
        if before > 0 and recent > 2 * before and recent > 0.001:
            flags.append("ACCELERATING")
        if temp and temp > 315 and f["temp_change_30t"] > 3:
            flags.append("HEATING (wear rises with bus temperature; lower duty_cycle or add radiators)")
        if recent > 0:
            f["ticks_to_5pct"] = round(max(0.0, a2[1] - 0.05) / recent)
            if f["ticks_to_5pct"] < 150:
                flags.append("WRECK_SOON")
        if flags:
            f["flags"] = flags
            out.append(f)
    return sorted(out, key=lambda f: f.get("ticks_to_5pct", 10**9))


def _thrash(store, since: int) -> List[dict]:
    rows = store.conn.execute("SELECT created_tick, intent, actions FROM outbox WHERE created_tick >= ? "
                              "ORDER BY rowid", (since,)).fetchall()
    per: Dict[str, List[tuple]] = defaultdict(list)
    for r in rows:
        try:
            acts = json.loads(r["actions"])
        except Exception:
            continue
        for a in acts if isinstance(acts, list) else []:
            if a.get("kind") == "set_policy" and a.get("assembly_id"):
                per[a["assembly_id"]].append((r["created_tick"], a.get("duty_cycle"), (r["intent"] or "")[:40]))
    out = []
    for aid, lst in per.items():
        values = [v for _, v, _ in lst]
        flips = sum(1 for x, y in zip(values, values[1:]) if x is not None and y is not None and
                    (y - x) * ((values[values.index(x) - 1] if values.index(x) > 0 else x) - x) > 0)
        if len(lst) >= 3 and len(set(values)) >= 2:
            out.append({"assembly_id": aid, "set_policy_count": len(lst), "values": values[-6:],
                        "sources": [s for _, _, s in lst[-4:]], "direction_changes": flips,
                        "note": "several controllers (thermal reflex, site supervisor, Ops) are adjusting the same asset; "
                                "agree one owner and one target temperature"})
    return out


def _failures(store, since: int) -> List[dict]:
    rows = store.conn.execute("SELECT summary FROM action_receipts WHERE ok=0 AND tick >= ?", (since,)).fetchall()
    c = Counter(re.sub(r"[0-9.]+", "#", (r["summary"] or ""))[:90] for r in rows)
    return [{"error": k, "count": n} for k, n in c.most_common(6)]


def _ts(v) -> float:
    """Timestamps are stored either as epoch seconds or ISO strings."""
    if isinstance(v, (int, float)):
        return float(v)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _proposals(store, since_ts: float) -> dict:
    try:
        rows = store.conn.execute("SELECT department, status, created_at FROM agent_proposals ORDER BY id DESC "
                                  "LIMIT 200").fetchall()
        rows = [r for r in rows if _ts(r["created_at"]) >= since_ts]
    except Exception:
        return {}
    c = Counter((r["department"], r["status"]) for r in rows)
    return {f"{d}:{s}": n for (d, s), n in c.items()}


def _llm(store, since_ts: float) -> dict:
    try:
        rows = store.conn.execute("SELECT cycle_id AS agent, cost_usd, ts FROM agent_llm_usage ORDER BY id DESC "
                                  "LIMIT 400").fetchall()
        rows = [r for r in rows if _ts(r["ts"]) >= since_ts]
    except Exception:
        return {}
    c: Dict[str, float] = defaultdict(float)
    for r in rows:
        c[str(r["agent"]).split(":", 1)[-1]] += r["cost_usd"] or 0.0
    return {k: round(v, 2) for k, v in sorted(c.items(), key=lambda x: -x[1])}


def ops_review(store, state=None, repair=None, handoff=None, money_fn: Optional[Callable[[], str]] = None,
               window_ticks: int = 150) -> dict:
    """Deterministic self-diagnosis. Never raises: each section degrades to an error note."""
    out: dict = {}
    pulses = []
    try:
        pulses = _pulses(store)
        tick = pulses[-1][0] if pulses else None
        out["tick"] = tick
    except Exception as e:
        out["pulses_error"] = type(e).__name__
        tick = None
    since = (tick or 0) - window_ticks
    since_ts = time.time() - 3600
    sections = {
        "wear": lambda: _wear_findings(pulses),
        "controller_conflicts": lambda: _thrash(store, (tick or 0) - 60),
        "recurring_failures": lambda: _failures(store, since),
        "proposals_last_hour": lambda: _proposals(store, since_ts),
        "llm_usd_last_hour_by_agent": lambda: _llm(store, since_ts),
    }
    for k, fn in sections.items():
        try:
            out[k] = fn()
        except Exception as e:
            out[k] = {"error": type(e).__name__}
    if pulses and len(pulses) > 1:
        t1, d1 = pulses[-1]
        t0, d0 = min(pulses, key=lambda p: abs(p[0] - (t1 - 100)))
        dt = max(1, t1 - t0)
        out["income"] = {
            "beamed_per_tick_last_100": round(((d1.get("beamed_power_revenue_usd") or 0)
                                               - (d0.get("beamed_power_revenue_usd") or 0)) / dt, 1),
            "cash": d1.get("cash"), "cash_change_per_tick": round(((d1.get("cash") or 0) - (d0.get("cash") or 0)) / dt, 1)}
    if repair is not None:
        try:
            blockers = Counter()
            for r in repair.plan():
                for b in r.get("blockers") or []:
                    blockers[re.sub(r"have [0-9.]+t parts, [0-9.]+t avionics", "have ...", b)[:140]] += 1
            out["repair_blockers"] = [{"blocker": b, "assets": n} for b, n in blockers.most_common(4)]
        except Exception as e:
            out["repair_blockers"] = {"error": type(e).__name__}
    if handoff is not None:
        try:
            out["pending_handoffs"] = len(handoff.pending())
        except Exception:
            pass
    if money_fn is not None:
        try:
            out["scale_economics"] = money_fn()
        except Exception:
            pass
    out["how_to_use"] = ("Turn the worst findings into STANDING PRIORITIES (set_standing_priorities) and a memo to "
                         "the CEO with the decision you want; set watch conditions for anything that must wake the "
                         "org early.")
    return out


def get_priorities(store) -> dict:
    return store.get_meta(PRIORITIES_KEY, {}) or {}


def set_priorities(store, items: List[str], rationale: str, tick: Optional[int], author: str = "review") -> dict:
    if not isinstance(items, list) or not items:
        return {"error": "give 1-6 short priorities"}
    items = [str(i).strip()[:220] for i in items if str(i).strip()][:MAX_PRIORITIES]
    rec = {"items": items, "rationale": str(rationale)[:600], "tick": tick, "author": author, "at": time.time()}
    store.set_meta(PRIORITIES_KEY, rec)
    hist = store.get_meta(PRIORITIES_KEY + "_history", []) or []
    store.set_meta(PRIORITIES_KEY + "_history", (hist + [rec])[-30:])
    return {"ok": True, "priorities": items}


def priorities_text(store) -> str:
    p = get_priorities(store)
    if not p.get("items"):
        return ""
    lines = "; ".join(f"{i + 1}) {x}" for i, x in enumerate(p["items"]))
    return f"STANDING PRIORITIES (set by Strategy Review at t{p.get('tick')}): {lines}"[:1200]


def review_tools(ctx) -> list:
    """ctx: object with .store, .state, and optional .repair, .handoff, ._money_text."""
    from .tools import ToolSpec, _schema, _wrap

    def review(_a):
        return ops_review(ctx.store, ctx.state, getattr(ctx, "repair", None), getattr(ctx, "handoff", None),
                          getattr(ctx, "_money_text", None))

    def setp(a):
        tick = None
        try:
            tick = ctx.state.tick()
        except Exception:
            pass
        return set_priorities(ctx.store, a.get("priorities"), a.get("rationale", ""), tick)

    def getp(_a):
        return get_priorities(ctx.store) or {"items": []}
    return [
        ToolSpec("ops_review", "Self-diagnosis from our own records: accelerating wear and its thermal cause, scarce "
                 "repair inputs, controllers fighting over one asset, recurring failed actions, proposal outcomes, LLM "
                 "spend by agent, income trend and the economics of scaling.", _schema(), _wrap(review)),
        ToolSpec("set_standing_priorities", "Replace the company's standing priorities (1-6 short imperative lines, "
                 "most important first). They head every department's digest until changed.",
                 _schema({"priorities": {"type": "array", "items": {"type": "string"}},
                          "rationale": {"type": "string"}}, ["priorities", "rationale"]), _wrap(setp)),
        ToolSpec("get_standing_priorities", "Current standing priorities and who set them.", _schema(), _wrap(getp)),
    ]
