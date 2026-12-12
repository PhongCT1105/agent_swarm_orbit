"""Dynamic budget strategy: how much capital each department should get, given the match clock,
the cash cushion and each department's measured return on what it has spent.

The CEO and Treasury consult this engine; it never trades or spends itself.  The only write is
``apply_if_unset``, which seeds department budgets that are still zero.

Match phases (by ticks left until ``MATCH_END_TICK``):

    build     > 6000  capacity that pays back early compounds for the rest of the match
    compound  2500-6000  scale what is proven to earn
    harvest   600-2500   keep earning assets alive, stop opening frontiers
    endgame   < 600      only spend on hardware that is deployed and appraised before the end

Revenue attribution (since agent start = tick of the first ``agent_spend`` row):

    beamed + compute revenue delta  -> launch 40% / engineering 20% / ops 40%
    our utility_revenue delta       -> bizdev
    treasury                        -> realized trading P&L (currently 0, see TODO below)
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass
from typing import Any, Optional

from ..db import Store
from .memory import AgentMemory
from .org import DEPARTMENTS
from .state import GameState
from .tools import ToolSpec

MATCH_END_TICK = 10080

BUILD_MIN_REMAINING = 6000       # > 6000 left: build
COMPOUND_MIN_REMAINING = 2500    # 2500..6000: compound
HARVEST_MIN_REMAINING = 600      # 600..2499: harvest; < 600: endgame
PAYBACK_FRACTION = 0.5           # a project must pay back within half of the time left
BURN_WINDOW_SECONDS = 3600.0     # dynamic floor covers 2x the last hour's spend
BURN_MULTIPLE = 2.0
TILT_MIN, TILT_MAX = 0.5, 2.0
BUDGET_QUANTUM = 1000.0

DEPT_KEYS: tuple[str, ...] = tuple(d.key for d in DEPARTMENTS)

PHASE_WEIGHTS: dict[str, dict[str, float]] = {
    "build": {"launch": .35, "engineering": .15, "ops": .15, "bizdev": .10, "exploration": .10,
              "treasury": .05, "market": 0.0},
    "compound": {"launch": .30, "ops": .20, "engineering": .10, "bizdev": .15, "exploration": .05,
                 "treasury": .05, "market": 0.0},
    "harvest": {"ops": .25, "bizdev": .15, "launch": .10, "treasury": .05, "engineering": .05,
                "exploration": 0.0, "market": 0.0},
    "endgame": {"ops": .10, "treasury": .05, "launch": 0.0, "engineering": 0.0, "bizdev": 0.0,
                "exploration": 0.0, "market": 0.0},
}

# share of (beamed + compute) revenue credited to the departments that put the hardware up
HARDWARE_REVENUE_SPLIT = {"launch": 0.40, "engineering": 0.20, "ops": 0.40}

PHASE_NOTES = {
    "build": "Build: capacity that pays back early compounds for the rest of the match; fund proven revenue paths "
             "and cheap tests that de-risk big launches.",
    "compound": "Compound: scale what demonstrably earns; cut departments whose spend is not coming back.",
    "harvest": "Harvest: keep earning assets alive (FDIR, repairs, throttling); no new frontiers or long builds.",
    "endgame": "Endgame: only spend if hardware is deployed and appraised before the end; otherwise hold cash.",
}


@dataclass
class Phase:
    name: str
    remaining_ticks: int
    max_payback_ticks: int
    note: str


def _f(x: Any) -> float:
    try:
        return float(x) if x is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _floor_quantum(x: float) -> float:
    """Round down to BUDGET_QUANTUM (down, so the per-department amounts never sum above investable);
    the tiny epsilon absorbs float noise such as 0.15 * 1e6 = 149999.99999999997."""
    if x <= 0:
        return 0.0
    return float(math.floor(x / BUDGET_QUANTUM + 1e-9) * BUDGET_QUANTUM)


class BudgetStrategist:
    def __init__(self, state: GameState, memory: AgentMemory, store: Store, reserve_floor: float = 500_000.0):
        self.state = state
        self.memory = memory
        self.store = store
        self.reserve_floor = float(reserve_floor)

    # ------------------------------------------------------------- clock
    def phase(self, tick: int | None = None) -> Phase:
        known = True
        if tick is None:
            tick = self.state.tick()
            if tick is None:   # nothing ingested yet: assume the match is young
                tick, known = 0, False
        remaining = max(0, MATCH_END_TICK - int(tick))
        if remaining > BUILD_MIN_REMAINING:
            name = "build"
        elif remaining >= COMPOUND_MIN_REMAINING:
            name = "compound"
        elif remaining >= HARVEST_MIN_REMAINING:
            name = "harvest"
        else:
            name = "endgame"
        note = PHASE_NOTES[name] + ("" if known else " (tick unknown: assumed 0)")
        return Phase(name=name, remaining_ticks=remaining, max_payback_ticks=int(remaining * PAYBACK_FRACTION),
                     note=note)

    # -------------------------------------------------------------- cash
    def dynamic_floor(self) -> float:
        recent = self.memory.spent_since(time.time() - BURN_WINDOW_SECONDS)
        return max(self.reserve_floor, BURN_MULTIPLE * recent)

    # ----------------------------------------------------------- revenue
    def _company_id(self) -> Optional[str]:
        hello = self.store.get_meta("hello") or {}
        cid = hello.get("company_id") if isinstance(hello, dict) else None
        if cid:
            return cid
        snap = self.state.cached_snapshot() or {}
        return snap.get("company_id") or (snap.get("score") or {}).get("company_id")

    def _pulse_counters(self, since_tick: int) -> tuple[Optional[Any], Optional[Any]]:
        """(baseline row, latest row) of the cumulative revenue counters.  Baseline is the last pulse at or
        before ``since_tick`` (else the first one after it)."""
        cols = "tick, beamed_power_revenue_usd AS b, orbital_compute_revenue_usd AS c"
        c = self.store.conn
        base = c.execute(f"SELECT {cols} FROM telemetry_pulses WHERE tick <= ? "
                         "ORDER BY tick DESC, stream_epoch DESC, seq DESC LIMIT 1", (since_tick,)).fetchone()
        if base is None:
            base = c.execute(f"SELECT {cols} FROM telemetry_pulses WHERE tick > ? "
                             "ORDER BY tick ASC, stream_epoch ASC, seq ASC LIMIT 1", (since_tick,)).fetchone()
        latest = c.execute(f"SELECT {cols} FROM telemetry_pulses "
                           "ORDER BY tick DESC, stream_epoch DESC, seq DESC LIMIT 1").fetchone()
        return base, latest

    def _our_utility(self, row: Any, cid: Optional[str]) -> Optional[float]:
        if row is None or not cid:
            return None
        try:
            data = json.loads(row["data"])
        except ValueError:
            return None
        rows = data.get("leaderboard") if isinstance(data, dict) else None
        for r in rows or []:
            sc = (r or {}).get("score") or {}
            if sc.get("company_id") == cid:
                return _f(sc.get("utility_revenue"))
        return None

    def revenue_since(self, since_tick: int) -> dict:
        since_tick = int(since_tick)
        base, latest = self._pulse_counters(since_tick)
        beamed = compute = 0.0
        if base is not None and latest is not None:
            # counters are cumulative; clamp so a server-side reset never shows up as negative revenue
            beamed = max(0.0, _f(latest["b"]) - _f(base["b"]))
            compute = max(0.0, _f(latest["c"]) - _f(base["c"]))

        utility = 0.0
        cid = self._company_id()
        if cid:
            c = self.store.conn
            lb_base = c.execute("SELECT tick, data FROM market_snapshots WHERE source='leaderboard' AND tick <= ? "
                                "ORDER BY tick DESC, id DESC LIMIT 1", (since_tick,)).fetchone()
            if lb_base is None:
                lb_base = c.execute("SELECT tick, data FROM market_snapshots WHERE source='leaderboard' AND tick > ? "
                                    "ORDER BY tick ASC, id ASC LIMIT 1", (since_tick,)).fetchone()
            lb_latest = c.execute("SELECT tick, data FROM market_snapshots WHERE source='leaderboard' "
                                  "ORDER BY id DESC LIMIT 1").fetchone()
            u0, u1 = self._our_utility(lb_base, cid), self._our_utility(lb_latest, cid)
            if u0 is not None and u1 is not None:
                utility = max(0.0, u1 - u0)

        return {"since_tick": since_tick, "to_tick": int(latest["tick"]) if latest is not None else None,
                "beamed": beamed, "compute": compute, "utility": utility,
                "total": beamed + compute + utility}

    # --------------------------------------------------------- scorecard
    def _agent_start_tick(self) -> Optional[int]:
        r = self.store.conn.execute(
            "SELECT tick FROM agent_spend WHERE tick IS NOT NULL ORDER BY id ASC LIMIT 1").fetchone()
        return int(r["tick"]) if r else None

    def scorecard(self) -> dict[str, dict]:
        start = self._agent_start_tick()
        attributed = {k: 0.0 for k in DEPT_KEYS}
        if start is not None:
            rev = self.revenue_since(start)
            hardware = rev["beamed"] + rev["compute"]
            for dept, share in HARDWARE_REVENUE_SPLIT.items():
                attributed[dept] += share * hardware
            attributed["bizdev"] += rev["utility"]
            # TODO: credit treasury with realized trading P&L (fills from post_market_order / spot_trade
            # versus cost basis) once that ledger exists; until then treasury's attributed revenue is 0.
        out: dict[str, dict] = {}
        for dept in DEPT_KEYS:
            spent = self.memory.total_spent(f"{dept}:")
            att = attributed[dept]
            out[dept] = {"spent": spent, "attributed_revenue": att,
                         "roi": (att - spent) / spent if spent > 0 else None}
        return out

    # --------------------------------------------------------- recommend
    def _weights(self, phase: str, scorecard: dict[str, dict]) -> dict[str, float]:
        base = PHASE_WEIGHTS[phase]
        total = sum(base.values())
        tilted: dict[str, float] = {}
        for dept in DEPT_KEYS:
            w = base.get(dept, 0.0)
            roi = (scorecard.get(dept) or {}).get("roi")
            if roi is not None:
                w *= min(TILT_MAX, max(TILT_MIN, 1.0 + roi))
            tilted[dept] = w
        s = sum(tilted.values())
        if s <= 0:
            return tilted
        return {d: w * total / s for d, w in tilted.items()}

    def recommend(self, tick: int | None = None) -> dict:
        ph = self.phase(tick)
        cash_raw = self.state.cash()
        cash = _f(cash_raw)
        floor = self.dynamic_floor()
        investable = max(0.0, cash - floor)
        sc = self.scorecard()
        weights = self._weights(ph.name, sc)
        budgets = {d: _floor_quantum(investable * weights[d]) for d in DEPT_KEYS}

        rules = [
            f"phase {ph.name}: {ph.remaining_ticks} ticks left; approve only projects with payback "
            f"< {ph.max_payback_ticks} ticks",
            f"keep dynamic floor ${floor:,.0f} in cash (max of reserve ${self.reserve_floor:,.0f} and "
            f"{BURN_MULTIPLE:g}x the last hour's spend); never approve spend that breaches it",
        ]
        if cash_raw is None:
            rules.append("cash unknown (no telemetry pulse yet): treat investable as $0 and freeze capex")
        elif investable <= 0:
            rules.append(f"no investable cash: cash ${cash:,.0f} is at or below the floor; freeze capex, "
                         "only routine FDIR spend")
        if ph.name == "build":
            rules.append("build: fund capacity on proven revenue paths first; cheap test stands before big launches")
        elif ph.name == "compound":
            rules.append("compound: scale what earns; departments with negative ROI get their budget tilted down")
        elif ph.name == "harvest":
            rules.append("harvest: prioritise keeping earning assets alive (repairs, throttling); "
                         "no new frontiers or exploration")
        else:
            rules.append(f"endgame: no new launches unless deploy completes before tick {MATCH_END_TICK}")
            rules.append("endgame: only spend if hardware is deployed and appraised before the end")
        for dept in DEPT_KEYS:
            roi = sc[dept]["roi"]
            if roi is None or PHASE_WEIGHTS[ph.name].get(dept, 0.0) <= 0:
                continue
            if roi <= 0:
                rules.append(f"{dept}: ROI {roi:+.0%} on ${sc[dept]['spent']:,.0f} spent; budget tilted down, "
                             "demand evidence before new capex")
            elif roi >= 1.0:
                rules.append(f"{dept}: ROI {roi:+.0%}; budget tilted up, fund its best next project")

        return {"phase": asdict(ph), "cash": cash, "dynamic_floor": floor, "investable": investable,
                "budgets": budgets, "weights": weights, "rules": rules, "scorecard": sc}

    def apply_if_unset(self, tick: int | None = None) -> dict[str, float]:
        rec = self.recommend(tick)
        applied: dict[str, float] = {}
        for dept, amount in rec["budgets"].items():
            if amount > 0 and self.memory.department_budget(dept) == 0:
                self.memory.set_department_budget(dept, amount, "strategist default")
                applied[dept] = amount
        return applied


# ------------------------------------------------------------------- tools
def _tick_arg(args: Any) -> Optional[int]:
    if not isinstance(args, dict):
        return None
    v = args.get("tick")
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        return int(v.strip())
    raise ValueError(f"tick must be an integer, got {v!r}")


def strategy_tools(strategist: BudgetStrategist) -> list[ToolSpec]:
    tick_schema = {"type": "object", "additionalProperties": False,
                   "properties": {"tick": {"type": "integer",
                                           "description": "evaluate at this tick (default: current tick)"}}}

    def safe(fn):
        def handler(args: Any) -> Any:
            try:
                return fn(args if isinstance(args, dict) else {})
            except Exception as e:  # tools report failures as data, never raise
                return {"error": f"{type(e).__name__}: {e}"}
        return handler

    return [
        ToolSpec("budget_advice",
                 "Recommended capital allocation per department for the current match phase: cash, dynamic "
                 "reserve floor, investable cash, budgets (ROI-tilted phase weights), approval rules, scorecard.",
                 tick_schema, safe(lambda a: strategist.recommend(_tick_arg(a)))),
        ToolSpec("department_scorecard",
                 "Per department: capital spent (agent_spend by '<dept>:' source), revenue attributed since agent "
                 "start, and ROI ((attributed - spent) / spent; null when nothing spent).",
                 {"type": "object", "properties": {}, "additionalProperties": False},
                 safe(lambda a: strategist.scorecard())),
        ToolSpec("match_phase",
                 "Match phase (build/compound/harvest/endgame), ticks remaining until "
                 f"{MATCH_END_TICK} and the maximum acceptable payback period.",
                 tick_schema, safe(lambda a: asdict(strategist.phase(_tick_arg(a))))),
    ]
