"""Agent-set spending limits inside hard bounds enforced in code.

The CEO agent may retune the policy gate's numbers (per-cycle cap, per-hour cap, test-stand budget,
reserve floor) as the company's cash changes. Every request is clamped to HARD bounds that the agent
cannot move: caps scale with cash but never exceed a fixed fraction of it, the test budget has an
absolute ceiling, and the reserve floor can be raised but never lowered below $500k. Accepted limits
are persisted (meta key ``agent_spending_limits``) and every change is logged to
``agent_limit_changes`` so the human team can audit it.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..db import Store
from .gate import GateConfig

META_KEY = "agent_spending_limits"
FIELDS = ("max_spend_per_cycle", "max_spend_per_hour", "test_budget", "reserve_floor")

# Hard bounds (not agent-settable).
MIN_RESERVE = 500_000.0
MAX_RESERVE_FRAC = 0.80          # floor may be raised up to 80% of cash
MIN_CYCLE_CAP = 50_000.0
CYCLE_CAP_FRAC = 0.25            # per-cycle cap <= max($450k, 25% of cash)
CYCLE_CAP_BASE = 450_000.0
HOUR_CAP_FRAC = 0.60             # window cap <= max($600k, 60% of cash); window = last 240 game ticks
HOUR_CAP_BASE = 600_000.0
MAX_TEST_BUDGET = 50_000.0

DEFAULTS = {"max_spend_per_cycle": 450_000.0, "max_spend_per_hour": 600_000.0,
            "test_budget": 16_000.0, "reserve_floor": MIN_RESERVE}


@dataclass
class Bounds:
    lo: float
    hi: float

    def clamp(self, v: float) -> float:
        return max(self.lo, min(self.hi, v))


def bounds(cash: Optional[float], current: dict) -> dict[str, Bounds]:
    c = max(0.0, float(cash or 0.0))
    cycle_hi = max(CYCLE_CAP_BASE, CYCLE_CAP_FRAC * c)
    hour_hi = max(HOUR_CAP_BASE, HOUR_CAP_FRAC * c)
    return {
        "max_spend_per_cycle": Bounds(MIN_CYCLE_CAP, cycle_hi),
        "max_spend_per_hour": Bounds(max(MIN_CYCLE_CAP, min(current.get("max_spend_per_cycle", MIN_CYCLE_CAP),
                                                            hour_hi)), hour_hi),
        "test_budget": Bounds(0.0, MAX_TEST_BUDGET),
        "reserve_floor": Bounds(MIN_RESERVE, max(MIN_RESERVE, MAX_RESERVE_FRAC * c)),
    }


class SpendingLimits:
    def __init__(self, store: Store, config: GateConfig, cash_fn: Callable[[], Optional[float]],
                 on_change: Optional[Callable[[dict], None]] = None):
        self.store, self.config, self.cash_fn, self.on_change = store, config, cash_fn, on_change
        store.conn.execute("CREATE TABLE IF NOT EXISTS agent_limit_changes (id INTEGER PRIMARY KEY, tick INTEGER, "
                           "field TEXT, old REAL, new REAL, requested REAL, reason TEXT, created_at REAL)")
        saved = store.get_meta(META_KEY) or {}
        merged = dict(DEFAULTS)
        merged.update({k: float(v) for k, v in saved.items() if k in FIELDS})
        # Never start below the defaults' safety: reserve >= MIN_RESERVE, test budget <= MAX.
        merged["reserve_floor"] = max(MIN_RESERVE, merged["reserve_floor"])
        merged["test_budget"] = min(MAX_TEST_BUDGET, max(0.0, merged["test_budget"]))
        self._apply(merged)

    def current(self) -> dict:
        return {k: float(getattr(self.config, k)) for k in FIELDS}

    def _apply(self, values: dict) -> None:
        for k, v in values.items():
            setattr(self.config, k, float(v))
        self.store.set_meta(META_KEY, self.current())
        if self.on_change:
            self.on_change(self.current())

    def describe(self) -> dict:
        cur = self.current()
        b = bounds(self.cash_fn(), cur)
        return {"current": cur, "allowed": {k: [round(v.lo), round(v.hi)] for k, v in b.items()},
                "rules": "caps scale with cash: per-cycle <= max($450k, 25% cash), per-window (last 240 ticks, ~10 real min) <= max($600k, 60% cash) "
                         "and >= per-cycle; test budget <= $50k; reserve floor >= $500k (raise only up to 80% cash)."}

    def set(self, requested: dict, reason: str, tick: Optional[int] = None) -> dict:
        req = {k: float(v) for k, v in requested.items() if k in FIELDS and v is not None}
        if not req:
            return {"_error": True, "error": f"give at least one of {list(FIELDS)}"}
        cur = self.current()
        new = dict(cur)
        new.update(req)
        b = bounds(self.cash_fn(), new)
        applied, clamped = {}, {}
        for k, v in req.items():
            cv = round(b[k].clamp(v), 2)
            if cv != v:
                clamped[k] = {"requested": v, "applied": cv, "allowed": [round(b[k].lo), round(b[k].hi)]}
            new[k] = cv
        # Keep hour cap >= cycle cap after clamping.
        if new["max_spend_per_hour"] < new["max_spend_per_cycle"]:
            new["max_spend_per_hour"] = min(b["max_spend_per_hour"].hi, new["max_spend_per_cycle"])
        now = time.time()
        for k in FIELDS:
            if new[k] != cur[k]:
                applied[k] = new[k]
                self.store.conn.execute(
                    "INSERT INTO agent_limit_changes(tick,field,old,new,requested,reason,created_at) VALUES(?,?,?,?,?,?,?)",
                    (tick, k, cur[k], new[k], req.get(k), reason[:500], now))
        if applied:
            self._apply(new)
        return {"applied": applied, "clamped": clamped, "limits": self.current()}

    def history(self, limit: int = 20) -> list[dict]:
        rows = self.store.conn.execute("SELECT tick, field, old, new, requested, reason FROM agent_limit_changes "
                                       "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
