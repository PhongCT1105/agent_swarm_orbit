"""Code-side policy gate: every batch the planner submits is checked here first."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from groundseg.config import ROOT

from .costs import CostContext, estimate_batch_cost
from .schema import ActionSchema

EVIDENCE_MARKER = "NEW EVIDENCE:"
UNKNOWN_BLUEPRINT = "<unknown blueprint>"


@dataclass
class GateConfig:
    reserve_floor: float = 500_000.0
    max_spend_per_cycle: float = 450_000.0
    max_spend_per_hour: float = 600_000.0
    test_budget: float = 5_000.0
    pilot_min_ticks: int = 10
    stop_file: Path = ROOT / "data" / "STOP"
    blocked_kinds: frozenset[str] = frozenset({"draw_credit"})
    flagged_kinds: frozenset[str] = frozenset({
        "scrap_assembly", "delete_blueprint", "delete_flight_software",
        "delete_site_autonomy", "cancel_listing", "cancel_p2p_proposal", "cancel_market_order",
        "cancel_queued_command"})


@dataclass
class GateContext:
    cash: float | None
    cycle_spent: float
    hour_spent: float
    test_spent: float
    kit_blueprints: dict[str, str]                  # kit id or label -> blueprint name
    pair_history_ticks: dict[tuple[str, str], int]  # (blueprint name, node) -> ticks observed
    losing_pairs: set[tuple[str, str]]


@dataclass
class GateVerdict:
    approved: bool
    est_cost: float
    reasons: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def _usd(x: float) -> str:
    return f"${x:,.0f}"


class PolicyGate:
    def __init__(self, config: GateConfig, schema: ActionSchema, costs: CostContext):
        self.config = config
        self.schema = schema
        self.costs = costs

    def stopped(self) -> bool:
        return Path(self.config.stop_file).exists()

    # -- money rules shared by batches and test stands ---------------------
    def _spend_reasons(self, est: float, ctx: GateContext) -> list[str]:
        cfg = self.config
        if est <= 0:
            return []
        if ctx.cash is None:
            return [f"cash unknown: refusing spend of {_usd(est)} until a cash reading arrives"]
        reasons = []
        if ctx.cash - est < cfg.reserve_floor:
            reasons.append(f"reserve floor: cash {_usd(ctx.cash)} - cost {_usd(est)} = {_usd(ctx.cash - est)}"
                           f" < reserve {_usd(cfg.reserve_floor)}")
        if ctx.cycle_spent + est > cfg.max_spend_per_cycle:
            reasons.append(f"cycle cap: spent {_usd(ctx.cycle_spent)} + cost {_usd(est)}"
                           f" > {_usd(cfg.max_spend_per_cycle)} per cycle")
        if ctx.hour_spent + est > cfg.max_spend_per_hour:
            reasons.append(f"hour cap: spent {_usd(ctx.hour_spent)} in last 240 ticks + cost {_usd(est)}"
                           f" > {_usd(cfg.max_spend_per_hour)} per 240-tick window")
        return reasons

    def _pilot_reasons(self, actions: list[dict], ctx: GateContext, rationale: str) -> list[str]:
        cfg = self.config
        counts: Counter[tuple[str, str]] = Counter()
        pairs: set[tuple[str, str]] = set()
        for a in actions:
            if a.get("kind") != "launch_transit" or not a.get("kits"):
                continue
            kits = a["kits"] if isinstance(a["kits"], list) else [a["kits"]]
            dest = str(a.get("destination_node") or a.get("target_body") or "?")
            for kit in kits:
                pair = (ctx.kit_blueprints.get(str(kit), UNKNOWN_BLUEPRINT), dest)
                pairs.add(pair)
                if ctx.pair_history_ticks.get(pair, 0) < cfg.pilot_min_ticks:
                    counts[pair] += 1
        reasons = []
        for (bp, dest), n in sorted(counts.items()):
            if n > 1:
                hist = ctx.pair_history_ticks.get((bp, dest), 0)
                reasons.append(f"pilot rule: {n} kits of {bp} to {dest} but only {hist} ticks of history"
                               f" (< {cfg.pilot_min_ticks}); send 1 pilot first")
        if EVIDENCE_MARKER not in (rationale or ""):
            for bp, dest in sorted(pairs & set(ctx.losing_pairs)):
                reasons.append(f"losing pair: {bp} at {dest} lost money before; rationale must contain"
                               f" '{EVIDENCE_MARKER} ...' to retry")
        return reasons

    # -- public API ---------------------------------------------------------
    def check(self, actions: list[dict], ctx: GateContext, rationale: str = "") -> GateVerdict:
        if self.stopped():
            return GateVerdict(False, 0.0, [f"kill switch: {self.config.stop_file} exists; nothing is dispatched"], [])
        errors = self.schema.validate_batch(actions)
        if errors:
            return GateVerdict(False, 0.0, [f"schema: {e}" for e in errors], [])

        est = estimate_batch_cost(actions, self.costs)
        flags = sorted({a["kind"] for a in actions if a["kind"] in self.config.flagged_kinds})
        reasons: list[str] = []
        blocked = sorted({a["kind"] for a in actions if a["kind"] in self.config.blocked_kinds})
        for kind in blocked:
            reasons.append(f"blocked kind: {kind} is not allowed")
        reasons.extend(self._spend_reasons(est, ctx))
        reasons.extend(self._pilot_reasons(actions, ctx, rationale))
        return GateVerdict(not reasons, est, reasons, flags)

    def check_test_stand(self, kind: str, ctx: GateContext) -> GateVerdict:
        if self.stopped():
            return GateVerdict(False, 0.0, [f"kill switch: {self.config.stop_file} exists; nothing is dispatched"], [])
        if kind == "flight":
            fee = self.costs.hitl_flight_fee
        elif kind == "autonomy":
            fee = self.costs.hitl_autonomy_fee
        else:
            return GateVerdict(False, 0.0, [f"test stand: unknown kind {kind!r} (flight|autonomy)"], [])
        reasons = []
        if ctx.test_spent + fee > self.config.test_budget:
            reasons.append(f"test budget: spent {_usd(ctx.test_spent)} + {kind} fee {_usd(fee)}"
                           f" > budget {_usd(self.config.test_budget)}")
        reasons.extend(self._spend_reasons(fee, ctx))
        return GateVerdict(not reasons, fee, reasons, [])
