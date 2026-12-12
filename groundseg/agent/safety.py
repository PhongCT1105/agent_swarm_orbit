"""Stateful safety layer: circuit breakers that sit on top of the stateless policy gate.

The gate (``gate.py``) judges one batch at a time.  This layer watches the game over
time and freezes capital spending when something looks wrong:

  (a) drawdown       -- our NEV (leaderboard) or, failing that, pulse cash fell more than
                        ``drawdown_pct`` below its peak within ``drawdown_window_ticks``;
  (b) failed receipts -- ``max_failed_receipts`` or more failed action receipts (weather
                        scrubs excluded) within ``failure_window_ticks``;
  (c) external spend -- pulse cash dropped over the last ``EXTERNAL_WINDOW_TICKS`` ticks by
                        more than our own recorded spend plus ``external_spend_usd``.

A tripped breaker writes a freeze row to ``agent_safety_events`` lasting ``freeze_ticks``;
the freeze is read back from the table, so it survives restarts and is shared by every
``SafetyLayer`` instance on the same store.  After a freeze (or a manual unfreeze) the
breakers only look at evidence from that tick on, so the same evidence never re-trips.

``check`` adds batch-level guards that need history: capex freeze, duplicate batches,
a per-cycle batch rate limit and asset preflight checks.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from groundseg.db import Store

from .memory import AgentMemory
from .state import GameState
from .tools import ToolSpec

CAPEX_KINDS: frozenset[str] = frozenset({
    "build_assembly", "launch_transit", "spot_trade", "post_market_order", "propose_p2p_contract",
    "submit_rfp_bid", "build_earth_pad", "commission_shipyard_build", "buy_depot_fuel"})

EXTERNAL_WINDOW_TICKS = 10
SECONDS_PER_TICK = 2.5
# wall-clock slack when mapping the tick window onto agent_spend timestamps (spend is
# recorded when a batch is queued, slightly before the cash moves)
SPEND_SLACK_SECONDS = 30.0
WEATHER_SCRUB_PREFIX = "WEATHER SCRUB"
DUPLICATE_STATUSES = ("queued", "dry_run", "pending", "ambiguous")
IN_TRANSIT_BLOCKED_KINDS = ("deploy_kit", "repack_assembly", "scrap_assembly")
MAX_FAILED_SUMMARIES = 10
SUMMARY_CHARS = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_safety_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick INTEGER,
    kind TEXT NOT NULL,
    reasons TEXT NOT NULL,
    until_tick INTEGER,
    created_at REAL NOT NULL
);
"""


@dataclass
class SafetyConfig:
    drawdown_pct: float = 0.15
    drawdown_window_ticks: int = 200
    max_failed_receipts: int = 3
    failure_window_ticks: int = 40
    freeze_ticks: int = 60
    duplicate_window_ticks: int = 30
    external_spend_usd: float = 50_000.0
    max_batches_per_cycle: int = 12


@dataclass
class SafetyStatus:
    frozen: bool
    reasons: list[str] = field(default_factory=list)
    until_tick: Optional[int] = None

    def to_dict(self) -> dict:
        return asdict(self)


def _usd(x: float) -> str:
    return f"${x:,.0f}"


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _canonical(actions: Any) -> str:
    return json.dumps(actions, sort_keys=True, separators=(",", ":"), default=str)


def is_capex(action: Any) -> bool:
    """True when the action can commit cash.  Sales (spot_trade with delta_tonnes <= 0,
    post_market_order side 'sell') are not capex; unparseable quantities count as capex."""
    if not isinstance(action, dict):
        return False
    kind = action.get("kind")
    if kind not in CAPEX_KINDS:
        return False
    if kind == "spot_trade":
        delta = _num(action.get("delta_tonnes"))
        return delta is None or delta > 0
    if kind == "post_market_order":
        return action.get("side") != "sell"
    return True


class SafetyLayer:
    def __init__(self, store: Store, memory: AgentMemory, state: GameState,
                 config: Optional[SafetyConfig] = None):
        self.store = store
        self.memory = memory
        self.state = state
        self.config = config if config is not None else SafetyConfig()
        self.conn = store.conn
        self.conn.executescript(SCHEMA)

    # ------------------------------------------------------------ events
    def _last_event(self) -> Optional[dict]:
        r = self.conn.execute("SELECT * FROM agent_safety_events ORDER BY id DESC LIMIT 1").fetchone()
        if not r:
            return None
        d = dict(r)
        try:
            d["reasons"] = json.loads(d["reasons"])
        except ValueError:
            d["reasons"] = [str(d["reasons"])]
        return d

    def _record(self, tick: Optional[int], kind: str, reasons: list[str], until_tick: Optional[int]) -> None:
        self.conn.execute(
            "INSERT INTO agent_safety_events(tick, kind, reasons, until_tick, created_at) VALUES(?,?,?,?,?)",
            (tick, kind, json.dumps(reasons), until_tick, time.time()))

    # ---------------------------------------------------------- breakers
    def _company_id(self) -> Optional[str]:
        hello = self.store.get_meta("hello")
        if isinstance(hello, dict) and hello.get("company_id"):
            return str(hello["company_id"])
        return None

    def _nev_series(self, start: int, tick: int) -> list[tuple[int, float]]:
        cid = self._company_id()
        if not cid:
            return []
        rows = self.conn.execute(
            "SELECT tick, data FROM market_snapshots WHERE source='leaderboard' AND tick >= ? AND tick <= ? "
            "ORDER BY tick, id", (start, tick)).fetchall()
        out: list[tuple[int, float]] = []
        for r in rows:
            try:
                data = json.loads(r["data"])
            except ValueError:
                continue
            entries = data.get("leaderboard") if isinstance(data, dict) else data
            for e in entries if isinstance(entries, list) else []:
                if not isinstance(e, dict):
                    continue
                score = e.get("score") if isinstance(e.get("score"), dict) else e
                if str(score.get("company_id") or e.get("company_id")) != cid:
                    continue
                nev = _num(score.get("net_economic_value"))
                if nev is not None:
                    out.append((int(r["tick"]), nev))
                break
        return out

    def _cash_series(self, start: int, tick: int) -> list[tuple[int, float, Optional[float]]]:
        """(tick, cash, received_at) for every pulse in [start, tick]."""
        rows = self.conn.execute(
            "SELECT t.tick, t.cash, p.received_at FROM telemetry_pulses t LEFT JOIN packets p "
            "ON p.stream_epoch = t.stream_epoch AND p.seq = t.seq "
            "WHERE t.tick >= ? AND t.tick <= ? AND t.cash IS NOT NULL ORDER BY t.tick, t.seq",
            (start, tick)).fetchall()
        return [(int(r["tick"]), float(r["cash"]), r["received_at"]) for r in rows]

    def _drawdown(self, tick: int, baseline: Optional[int]) -> Optional[str]:
        cfg = self.config
        start = tick - cfg.drawdown_window_ticks
        if baseline is not None:
            start = max(start, baseline)
        series: list[tuple[int, float]] = self._nev_series(start, tick)
        label = "NEV"
        if not series:
            series = [(t, c) for t, c, _ in self._cash_series(start, tick)]
            label = "cash"
        if len(series) < 2:
            return None
        peak_tick, peak = max(series, key=lambda x: x[1])
        cur_tick, cur = series[-1]
        if peak <= 0:
            return None
        drop = (peak - cur) / peak
        if drop > cfg.drawdown_pct:
            return (f"drawdown breaker: {label} {_usd(cur)} at tick {cur_tick} is {drop:.1%} below its peak "
                    f"{_usd(peak)} at tick {peak_tick} (limit {cfg.drawdown_pct:.0%} within "
                    f"{cfg.drawdown_window_ticks} ticks)")
        return None

    def _failed_receipts(self, tick: int, baseline: Optional[int]) -> Optional[str]:
        cfg = self.config
        start = tick - cfg.failure_window_ticks
        q = ("SELECT tick, summary FROM action_receipts WHERE ok = 0 AND tick >= ? AND tick <= ? "
             "AND (summary IS NULL OR substr(summary, 1, ?) != ?)")
        args: list[Any] = [start, tick, len(WEATHER_SCRUB_PREFIX), WEATHER_SCRUB_PREFIX]
        if baseline is not None:
            q += " AND tick > ?"
            args.append(baseline)
        rows = self.conn.execute(q + " ORDER BY tick", args).fetchall()
        if len(rows) < cfg.max_failed_receipts:
            return None
        last = str(rows[-1]["summary"] or "")[:160]
        return (f"failed receipts breaker: {len(rows)} failed receipts in ticks {rows[0]['tick']}-{rows[-1]['tick']}"
                f" (limit {cfg.max_failed_receipts} within {cfg.failure_window_ticks} ticks); latest: {last}")

    def _external_spend(self, tick: int, baseline: Optional[int]) -> Optional[str]:
        cfg = self.config
        start = tick - EXTERNAL_WINDOW_TICKS
        if baseline is not None:
            start = max(start, baseline)
        series = self._cash_series(start, tick)
        if len(series) < 2:
            return None
        first_tick, first_cash, first_ts = series[0]
        last_tick, last_cash, _ = series[-1]
        drop = first_cash - last_cash
        if drop <= cfg.external_spend_usd:
            return None
        since_ts = (first_ts if first_ts is not None else time.time() - EXTERNAL_WINDOW_TICKS * SECONDS_PER_TICK)
        known_ts = self.memory.spent_since(float(since_ts) - SPEND_SLACK_SECONDS)
        r = self.conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM agent_spend WHERE tick >= ? AND tick <= ?",
                              (first_tick, last_tick)).fetchone()
        known = max(known_ts, float(r["s"]))
        if drop > known + cfg.external_spend_usd:
            return (f"external spend breaker: cash fell {_usd(drop)} ({_usd(first_cash)} -> {_usd(last_cash)}, "
                    f"ticks {first_tick}-{last_tick}) but recorded spend is only {_usd(known)} "
                    f"(+{_usd(cfg.external_spend_usd)} allowance)")
        return None

    # -------------------------------------------------------------- public
    def status(self, tick: Optional[int] = None) -> SafetyStatus:
        if tick is None:
            tick = self.state.tick()
        last = self._last_event()
        if last and last["kind"] == "freeze":
            until = last["until_tick"]
            if tick is None or until is None or tick < int(until):
                return SafetyStatus(True, list(last["reasons"]), None if until is None else int(until))
        if tick is None:
            return SafetyStatus(False, [], None)
        baseline = int(last["tick"]) if last and last["tick"] is not None else None
        reasons = [r for r in (self._drawdown(tick, baseline), self._failed_receipts(tick, baseline),
                               self._external_spend(tick, baseline)) if r]
        if not reasons:
            return SafetyStatus(False, [], None)
        until = tick + self.config.freeze_ticks
        self._record(tick, "freeze", reasons, until)
        return SafetyStatus(True, reasons, until)

    def check(self, actions: list[dict], tick: Optional[int], cycle_batches: int = 0) -> list[str]:
        cfg = self.config
        if tick is None:
            tick = self.state.tick()
        acts = [a for a in actions if isinstance(a, dict)] if isinstance(actions, list) else []
        reasons: list[str] = []

        st = self.status(tick)
        if st.frozen:
            capex = sorted({str(a.get("kind")) for a in acts if is_capex(a)})
            if capex:
                until = f"until tick {st.until_tick}" if st.until_tick is not None else "until unfrozen"
                reasons.append(f"capex frozen: {', '.join(capex)} blocked {until} ({'; '.join(st.reasons)})")

        if actions:
            dup = self._duplicate(actions, tick)
            if dup:
                reasons.append(dup)

        if cycle_batches >= cfg.max_batches_per_cycle:
            reasons.append(f"batch rate limit: {cycle_batches} batches already this cycle "
                           f"(max {cfg.max_batches_per_cycle})")

        reasons.extend(self._preflight(acts))
        return reasons

    def _duplicate(self, actions: Any, tick: Optional[int]) -> Optional[str]:
        cfg = self.config
        marks = ",".join("?" * len(DUPLICATE_STATUSES))
        if tick is not None:
            rows = self.conn.execute(
                f"SELECT idempotency_key, created_tick, actions FROM outbox WHERE status IN ({marks}) "
                f"AND created_tick >= ?", (*DUPLICATE_STATUSES, tick - cfg.duplicate_window_ticks)).fetchall()
        else:
            rows = self.conn.execute(
                f"SELECT idempotency_key, created_tick, actions FROM outbox WHERE status IN ({marks}) "
                f"AND created_at >= ?",
                (*DUPLICATE_STATUSES, time.time() - cfg.duplicate_window_ticks * SECONDS_PER_TICK)).fetchall()
        mine = _canonical(actions)
        for r in rows:
            try:
                theirs = _canonical(json.loads(r["actions"]))
            except ValueError:
                continue
            if theirs == mine:
                return (f"duplicate batch: identical actions already in outbox as {r['idempotency_key']} "
                        f"(tick {r['created_tick']}, window {cfg.duplicate_window_ticks} ticks)")
        return None

    def _preflight(self, acts: list[dict]) -> list[str]:
        relevant = [a for a in acts if a.get("kind") in ("launch_transit",) + IN_TRANSIT_BLOCKED_KINDS]
        if not relevant:
            return []
        assets = self.state.asset_latest()
        by_label = {str(a.get("label")): a for a in assets.values() if a.get("label")}

        def lookup(aid: Any) -> Optional[dict]:
            if aid is None:
                return None
            return assets.get(str(aid)) or by_label.get(str(aid))

        reasons: list[str] = []
        refuelled: set[str] = set()
        for a in acts:
            kind = a.get("kind")
            if kind in ("refuel_assembly", "buy_depot_fuel", "transfer_propellant"):
                for key in ("assembly_id", "spacecraft_id", "to_assembly_id", "target_assembly_id"):
                    if a.get(key) is not None:
                        refuelled.add(str(a[key]))
            elif kind == "launch_transit":
                aid = a.get("assembly_id")
                asm = lookup(aid)
                if asm is None:
                    reasons.append(f"preflight: launch_transit assembly {aid!r} not found in latest telemetry")
                    continue
                if asm.get("in_transit"):
                    reasons.append(f"preflight: launch_transit assembly {aid!r} is already in transit")
                fuel = _num(asm.get("fuel_t"))
                if fuel is not None and fuel <= 0 and str(aid) not in refuelled \
                        and str(asm.get("assembly_id")) not in refuelled:
                    reasons.append(f"preflight: launch_transit assembly {aid!r} has fuel_t=0 "
                                   f"(tick {asm.get('tick')}); refuel first")
            elif kind in IN_TRANSIT_BLOCKED_KINDS:
                aid = a.get("assembly_id") if kind != "deploy_kit" else (a.get("kit_id") or a.get("assembly_id"))
                asm = lookup(aid)
                if asm is not None and asm.get("in_transit"):
                    reasons.append(f"preflight: {kind} on {aid!r} which is in transit "
                                   f"(node {asm.get('node_id')}, tick {asm.get('tick')})")
        return reasons

    def reconcile(self, since_tick: int) -> dict:
        since = int(since_tick)
        queued = self.conn.execute("SELECT COUNT(*) AS n FROM outbox WHERE status='queued' AND created_tick >= ?",
                                   (since,)).fetchone()["n"]
        rows = self.conn.execute("SELECT tick, ok, summary FROM action_receipts WHERE tick >= ? "
                                 "ORDER BY stream_epoch, seq", (since,)).fetchall()
        ok = sum(1 for r in rows if r["ok"])
        failed = [r for r in rows if not r["ok"]]
        return {"since_tick": since, "queued": int(queued), "receipts_ok": ok, "receipts_failed": len(failed),
                "failed_summaries": [str(r["summary"] or "")[:SUMMARY_CHARS]
                                     for r in failed[-MAX_FAILED_SUMMARIES:]]}

    def unfreeze(self, reason: str) -> None:
        tick = self.state.tick()
        last = self._last_event()
        if last and last["tick"] is not None:
            tick = int(last["tick"]) if tick is None else max(int(tick), int(last["tick"]))
        self._record(tick, "unfreeze", [f"manual unfreeze: {reason}"], None)


def safety_tools(layer: SafetyLayer) -> list[ToolSpec]:
    def get_safety_status(_args: dict) -> dict:
        try:
            tick = layer.state.tick()
            st = layer.status(tick)
            rec = layer.reconcile(max(0, tick - 100) if tick is not None else 0)
            return {"tick": tick, "status": st.to_dict(), "reconcile": rec}
        except Exception as e:  # tools never raise
            return {"error": f"{type(e).__name__}: {e}"}

    return [ToolSpec(
        "get_safety_status",
        "Safety-layer circuit breakers: whether capital spending is frozen (and why, until which tick), plus a "
        "reconciliation of the last 100 ticks (queued batches, ok/failed receipts, failure summaries).",
        {"type": "object", "properties": {}, "additionalProperties": False},
        get_safety_status)]
