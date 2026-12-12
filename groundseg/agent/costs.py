"""Conservative cash-cost estimates for game actions (USD).

Rules (data/docs/skill.md, checked against real receipts in data/groundseg.sqlite3):

* ``spot_trade`` buys pay the ask, ``mid * (1 + bid_ask_spread / 2)`` (1.07x for a 0.14 spread), times the
  spaceport's regional multiplier, times a path-independent exponential AMM impact ``exp(k * q)`` integrated
  over the tonnes bought (k = 0.00026 for lox/lh2/rp1/lch4, 0.0052 for xenon, metals and parts).  Buys of
  the same commodity at the same hub in one batch continue up the same curve (receipts: 348 t LOX at $155/t,
  then 348 t more at $170/t = exp(0.00026 * 348)).
* ``build_assembly`` costs the blueprint ``import_cost`` x the spaceport ``manufacturing_cost_mult``
  (+8% when insured); ``use_local_fabrication`` costs $0 cash.
* ``post_market_order`` buys escrow ``limit * quantity`` plus the 50 bps clearing fee.
* ``build_earth_pad`` is $650,000, plus $250,000 with a ground dish.
* ``earth_surface_transfer`` costs $0.08 per tonne-km of great-circle distance.
* ``draw_credit`` charges a 2% origination fee; ``repay_credit`` pays the amount out of cash.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

UNKNOWN_COST = 1_000_000.0   # unknown commodity/blueprint or unparseable numbers on a cost-bearing kind
EARTH_PAD_COST = 650_000.0
GROUND_DISH_COST = 250_000.0
REPAIR_COST = 25_000.0       # Earth pad repair rate is undocumented; off-Earth repair is $0 cash with parts
RFP_BOND_FRACTION = 0.10
BID_ASK_SPREAD = 0.14
CLEARING_FEE_BPS = 50.0
INSURANCE_PREMIUM = 0.08
CREDIT_ORIGINATION_FEE = 0.02
SURFACE_FREIGHT_PER_T_KM = 0.08
EARTH_RADIUS_KM = 6371.0
MAX_GREAT_CIRCLE_KM = math.pi * EARTH_RADIUS_KM   # worst case when an endpoint is unknown
DEFAULT_ASSEMBLY_MASS_T = 100.0                    # surface transfer of an assembly whose mass is unknown
TICK_HOURS = 8.64
SUBSCRIPTION_REVIEW_TICKS = 40                     # recurring power purchases are priced to the next review
AMM_K_PROPELLANT = 0.00026
AMM_K_OTHER = 0.0052
PROPELLANTS = frozenset({"lox", "lh2", "rp1", "lch4"})


@dataclass
class CostContext:
    spot_prices: dict[str, float]      # commodity -> $/t mid (catalog["spot_prices_earth"])
    blueprints: dict[str, dict]        # keyed by BOTH blueprint id and name
    hitl_flight_fee: float = 2000.0
    hitl_autonomy_fee: float = 750.0
    spot_prices_by_hub: dict[str, dict[str, float]] = field(default_factory=dict)  # spaceport -> commodity -> mid
    spaceports: dict[str, dict] = field(default_factory=dict)       # id -> catalog earth_spaceports entry
    home_spaceport_id: Optional[str] = None                         # what node "earth" resolves to
    bid_ask_spread: float = BID_ASK_SPREAD
    clearing_fee_bps: float = CLEARING_FEE_BPS
    insurance_premium: float = INSURANCE_PREMIUM
    credit_fee: float = CREDIT_ORIGINATION_FEE
    assembly_masses: dict[str, float] = field(default_factory=dict)  # assembly id -> dry mass (t)

    @classmethod
    def from_catalog(cls, catalog: Optional[dict], snapshot: Optional[dict] = None,
                     home_spaceport_id: Optional[str] = None) -> "CostContext":
        """Everything the estimator can use from the catalog and the compact snapshot (both optional)."""
        cat = catalog if isinstance(catalog, dict) else {}
        snap = snapshot if isinstance(snapshot, dict) else {}
        prices = {k: float(v) for k, v in (cat.get("spot_prices_earth") or {}).items()
                  if _num(v) is not None}
        hubs: dict[str, dict[str, float]] = {}
        for hub, row in (cat.get("spot_prices_by_hub") or {}).items():
            if isinstance(row, dict):
                hubs[str(hub)] = {k: float(v) for k, v in row.items() if _num(v) is not None}
        ports = {str(s["id"]): s for s in (cat.get("earth_spaceports") or []) if isinstance(s, dict) and s.get("id")}
        bps: dict[str, dict] = {}
        for bid, bp in (snap.get("blueprints") or {}).items():
            if isinstance(bp, dict):
                bps[str(bid)] = bp
                if bp.get("name"):
                    bps[str(bp["name"])] = bp
        masses: dict[str, float] = {}
        for aid, a in (snap.get("assemblies") or {}).items():
            bp = bps.get(str((a or {}).get("blueprint_id")))
            m = _num((bp or {}).get("dry_mass_t"))
            if m is not None:
                masses[str(aid)] = m
        econ = cat.get("economy") or {}
        company, market = econ.get("company") or {}, econ.get("market") or {}
        out = cls(spot_prices=prices, blueprints=bps, spot_prices_by_hub=hubs, spaceports=ports,
                  home_spaceport_id=home_spaceport_id or snap.get("home_spaceport_id"), assembly_masses=masses)
        for attr, src, key in (("hitl_flight_fee", company, "hitl_flight_fee_usd"),
                               ("hitl_autonomy_fee", company, "hitl_autonomy_fee_usd"),
                               ("insurance_premium", company, "hull_insurance_premium"),
                               ("bid_ask_spread", market, "bid_ask_spread")):
            v = _num(src.get(key))
            if v is not None:
                setattr(out, attr, v)
        return out


def _num(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _product(*values) -> float:
    nums = [_num(v) for v in values]
    if any(n is None for n in nums):
        return UNKNOWN_COST
    out = 1.0
    for n in nums:
        out *= n
    return max(out, 0.0)


def _blueprint_field(action: dict, ctx: CostContext, key: str) -> float | None:
    bp = ctx.blueprints.get(str(action.get("blueprint_id")))
    if not isinstance(bp, dict):
        return None
    return _num(bp.get(key))


def _resolve_port(node, ctx: CostContext) -> Optional[str]:
    node = None if node is None else str(node)
    if node == "earth":
        return ctx.home_spaceport_id
    return node


def _port_mult(port: Optional[str], ctx: CostContext, key: str) -> float:
    sp = ctx.spaceports.get(port) if port else None
    m = _num((sp or {}).get(key))
    return m if m is not None and m > 0 else 1.0


def amm_k(commodity: str) -> float:
    return AMM_K_PROPELLANT if str(commodity) in PROPELLANTS else AMM_K_OTHER


def spot_buy_cost(mid: float, tonnes: float, prior_tonnes: float = 0.0, k: float = AMM_K_PROPELLANT,
                  spread: float = BID_ASK_SPREAD) -> float:
    """Cash for buying ``tonnes`` at the ask after ``prior_tonnes`` were already bought this tick:
    ``mid * (1 + spread/2) * integral(exp(k q) dq, prior, prior + tonnes)``."""
    if tonnes <= 0 or mid <= 0:
        return 0.0
    ask = mid * (1.0 + spread / 2.0)
    if k <= 0:
        return ask * tonnes
    return ask * (math.exp(k * (prior_tonnes + tonnes)) - math.exp(k * prior_tonnes)) / k


def _spot_mid(commodity: str, port: Optional[str], ctx: CostContext) -> float | None:
    hub = ctx.spot_prices_by_hub.get(port) if port else None
    if isinstance(hub, dict) and _num(hub.get(commodity)) is not None:
        return _num(hub.get(commodity))
    mid = _num(ctx.spot_prices.get(commodity))
    if mid is None:
        return None
    if commodity in PROPELLANTS:
        mid *= _port_mult(port, ctx, "propellant_cost_mult")
    return mid


def _great_circle_km(a: Optional[str], b: Optional[str], ctx: CostContext) -> float:
    pa, pb = ctx.spaceports.get(a or ""), ctx.spaceports.get(b or "")
    coords = [_num((p or {}).get(k)) for p in (pa, pb) for k in ("lat_deg", "lon_deg")]
    if any(c is None for c in coords):
        return MAX_GREAT_CIRCLE_KM
    la1, lo1, la2, lo2 = (math.radians(c) for c in coords)
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))


def _estimate(action: dict, ctx: CostContext, bought: dict) -> float:
    if not isinstance(action, dict):
        return 0.0
    kind = action.get("kind")
    if kind == "spot_trade":
        delta = _num(action.get("delta_tonnes"))
        if delta is None:
            return UNKNOWN_COST
        if delta <= 0:
            return 0.0
        commodity = str(action.get("commodity"))
        port = _resolve_port(action.get("node_id"), ctx)
        mid = _spot_mid(commodity, port, ctx)
        if mid is None:
            return UNKNOWN_COST
        key = (port, commodity)
        prior = bought.get(key, 0.0)
        bought[key] = prior + delta
        return spot_buy_cost(mid, delta, prior, amm_k(commodity), ctx.bid_ask_spread)
    if kind == "build_assembly":
        if action.get("use_local_fabrication") is True:
            return 0.0
        cost = _blueprint_field(action, ctx, "import_cost")
        if cost is None:
            return UNKNOWN_COST
        cost = max(cost, 0.0) * _port_mult(_resolve_port(action.get("node_id"), ctx), ctx, "manufacturing_cost_mult")
        if action.get("insured") is True:
            cost *= 1.0 + ctx.insurance_premium
        return cost
    if kind == "post_market_order":
        if action.get("side") != "buy":
            return 0.0
        return _product(action.get("limit_price"), action.get("quantity"), 1.0 + ctx.clearing_fee_bps / 10_000.0)
    if kind == "buy_depot_fuel":
        prop = action.get("propellant")
        if not isinstance(prop, dict):
            return UNKNOWN_COST
        tonnes = [_num(v) for v in prop.values()]
        if any(t is None for t in tonnes):
            return UNKNOWN_COST
        return _product(action.get("max_unit_price"), sum(tonnes))
    if kind == "propose_p2p_contract":
        return _product(action.get("payment"))
    if kind == "propose_consortium":
        return 0.0 if action.get("sponsor_bounty") is None else _product(action.get("sponsor_bounty"))
    if kind == "submit_rfp_bid":
        return _product(RFP_BOND_FRACTION, action.get("ask_payout"))
    if kind == "commission_shipyard_build":
        dry = _blueprint_field(action, ctx, "dry_mass_t")
        if dry is None:
            return UNKNOWN_COST
        return _product(action.get("max_fee_per_t"), dry)
    if kind == "build_earth_pad":
        return EARTH_PAD_COST + (GROUND_DISH_COST if action.get("with_ground_dish") is True else 0.0)
    if kind == "repair_assembly":
        return REPAIR_COST
    if kind == "draw_credit":
        return _product(action.get("amount"), ctx.credit_fee)
    if kind == "repay_credit":
        return _product(action.get("amount"))
    if kind == "subscribe_power_grid":
        return _product(action.get("max_kw"), TICK_HOURS, action.get("max_price_per_kwh"), SUBSCRIPTION_REVIEW_TICKS)
    if kind == "earth_surface_transfer":
        cargo = action.get("cargo") or {}
        if not isinstance(cargo, dict):
            return UNKNOWN_COST
        tonnes = [_num(v) for v in cargo.values()]
        if any(t is None for t in tonnes):
            return UNKNOWN_COST
        total = sum(max(t, 0.0) for t in tonnes)
        if action.get("assembly_id"):
            total += ctx.assembly_masses.get(str(action["assembly_id"]), DEFAULT_ASSEMBLY_MASS_T)
        km = _great_circle_km(_resolve_port(action.get("from_spaceport"), ctx),
                              _resolve_port(action.get("to_spaceport"), ctx), ctx)
        return SURFACE_FREIGHT_PER_T_KM * total * km
    return 0.0


def estimate_action_cost(action: dict, ctx: CostContext) -> float:
    return _estimate(action, ctx, {})


def estimate_batch_cost(actions: list[dict], ctx: CostContext) -> float:
    bought: dict = {}
    return sum(_estimate(a, ctx, bought) for a in actions)
