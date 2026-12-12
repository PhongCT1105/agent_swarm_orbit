"""Revenue opportunities: money-making actions our agents have never used (utility tariffs, P2P
sell orders, RFP bids, pad/dish pricing).  Pure read-only analysis over the latest stored
compact telemetry snapshot and market snapshots; it never submits anything."""
from __future__ import annotations

from typing import Any, Optional

from .digest import MATCH_END_TICK

# module kind -> utility the server can tariff on that asset (set_utility_tariff notes:
# depot, power_beamer, comms_relay, landing_pad, shipyard).  Shipyard first: it is our best asset.
UTILITY_MODULES = (
    ("shipyard_core", "shipyard", "shipyard_fee_per_t"),
    ("frame_shipyard", "shipyard", "shipyard_fee_per_t"),
    ("power_beamer", "power_beamer", "power_price_per_kwh"),
    ("solar_power_transmitter", "power_beamer", "power_price_per_kwh"),
    ("comms_relay", "comms_relay", "relay_price_per_cmd"),
    ("landing_pad", "landing_pad", "pad_fee_per_landing"),
    ("propellant_tank", "depot", "depot_price_per_t"),
)
DEFAULT_PRICE = {"shipyard_fee_per_t": 3000.0, "power_price_per_kwh": 0.30, "relay_price_per_cmd": 35.0,
                 "pad_fee_per_landing": 2500.0}
UNDERCUT = 0.9                      # price 10% under the cheapest rival at the same node
ASSUMED_BUILD_T = 8.0               # tonnes per rival shipyard commission (ZG-Fab-1 class dry mass)
ASSUMED_RELAY_CMDS_PER_TICK = 1.0
ASSUMED_POWER_KW_SOLD = 20.0
ASSUMED_HOURS_PER_TICK = 1.0
REPAIR_RESERVE = {"structural_parts": 1.0, "avionics": 0.2}     # per damaged asset at the node
DAMAGED_HEALTH = 0.95
PROPELLANTS = {"lox", "lh2", "lch4", "rp1", "xenon", "water_ice"}  # launch reserve, never sold here
CLEARING_FEE = 0.005
RFP_MIN_ASK_FRAC = 0.35


def _f(x: Any, d: Optional[float] = None) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def _latest(store, table: str, kind: str) -> Optional[dict]:
    try:
        row = store.latest_snapshot(table, kind) if store is not None else None
    except Exception:
        return None
    return row["data"] if row and isinstance(row.get("data"), dict) else None


def _snapshot(store, state) -> dict:
    snap = None
    if state is not None:
        try:
            snap = state.cached_snapshot()
        except Exception:
            snap = None
    if not isinstance(snap, dict):
        snap = _latest(store, "state_snapshots", "telemetry_compact")
    return snap or {}


def _market(store, state, source: str) -> dict:
    data = None
    if state is not None:
        try:
            data = state.market(source)
        except Exception:
            data = None
    if not isinstance(data, dict):
        data = _latest(store, "market_snapshots", source)
    return data or {}


def _owners() -> dict:
    try:
        from .org import action_owners
        return action_owners()
    except Exception:
        return {}


def _owner(kind: str, owners: dict) -> str:
    o = owners.get(kind) or []
    return o[0] if o else "unowned"


def _tick(snap: dict, state) -> Optional[int]:
    if snap.get("tick") is not None:
        return int(snap["tick"])
    try:
        return state.tick() if state is not None else None
    except Exception:
        return None


def _value(idea: dict, ticks_left: int) -> float:
    if idea.get("est_usd_total") is not None:
        return float(idea["est_usd_total"])
    return float(idea.get("est_usd_per_tick") or 0.0) * min(ticks_left, 200)


# ------------------------------------------------------------------ pieces
def _rival_tariffs(rfps: dict, me: Optional[str]) -> list[dict]:
    out = []
    for u in rfps.get("public_utilities") or []:
        if isinstance(u, dict) and u.get("company_id") != me and isinstance(u.get("tariff"), dict):
            out.append(u)
    return out


def _tariff_ideas(snap: dict, rfps: dict, listings: dict, owners: dict) -> list[dict]:
    me = snap.get("company_id")
    rivals = _rival_tariffs(rfps, me)
    bps = snap.get("blueprints") or {}
    ideas = []
    for aid, a in (snap.get("assemblies") or {}).items():
        if not isinstance(a, dict) or a.get("in_transit"):
            continue
        mods = (bps.get(a.get("blueprint_id")) or {}).get("modules") or []
        node = a.get("node_id")
        current = a.get("utility_tariff") or {}
        tariff = {"depot_price_per_t": {}, "pad_fee_per_landing": None, "power_price_per_kwh": None,
                  "public_access": True, "relay_price_per_cmd": None, "shipyard_fee_per_t": None}
        priced, evidence, risks, est_tick, est_total = [], [], [], 0.0, 0.0
        for mod, util, field in UTILITY_MODULES:
            if mod not in mods or tariff.get(field) not in (None, {}):
                continue
            if field == "depot_price_per_t":
                continue  # needs a commodity stock to sell from; inventory ideas cover it
            rival_prices = sorted(p for p in (_f((u.get("tariff") or {}).get(field)) for u in rivals
                                              if u.get("node_id") == node) if p and p > 0)
            if rival_prices:
                price = round(rival_prices[0] * UNDERCUT, 2)
                evidence.append(f"rivals at {node} charge {field}={rival_prices[:4]} -> undercut cheapest by 10%")
            else:
                price = DEFAULT_PRICE[field]
                evidence.append(f"no rival {field} at {node}; default {price}")
            tariff[field] = price
            priced.append(util)
            if field == "shipyard_fee_per_t":
                est_total += price * ASSUMED_BUILD_T
                risks.append("rival builds occupy our shipyard/wear it; may block our own fabrication")
            elif field == "power_price_per_kwh":
                est_tick += price * ASSUMED_POWER_KW_SOLD * ASSUMED_HOURS_PER_TICK
                bp = bps.get(a.get("blueprint_id")) or {}
                if not _f(bp.get("beam_capacity_kw"), 0.0):
                    risks.append("blueprint beam_capacity_kw=0: server may not treat this as a power_beamer")
                risks.append("grid sales may draw down power we sell into the beamed_energy market")
            elif field == "relay_price_per_cmd":
                est_tick += price * ASSUMED_RELAY_CMDS_PER_TICK
        if not priced:
            continue
        if current.get("public_access") and all(current.get(k) == tariff[k] for k in tariff if k != "depot_price_per_t"):
            continue  # already published at this price
        h = _f(a.get("health"))
        if h is not None and h < 0.5:
            risks.append(f"asset health {h:.2f}: a failure strands tariff customers (reliability score)")
        ideas.append({
            "idea": f"Publish {'+'.join(priced)} tariff on {a.get('label') or aid} ({aid}) at {node}",
            "est_usd_per_tick": round(est_tick, 2) if est_tick else None,
            "est_usd_total": round(est_total, 2) if est_total else None,
            "evidence": "; ".join(evidence) + f"; current tariff public_access={bool(current.get('public_access'))}",
            "owner_department": _owner("set_utility_tariff", owners),
            "action": {"kind": "set_utility_tariff", "assembly_id": aid, "tariff": tariff},
            "risks": "; ".join(risks) or "low: revenue only when rivals choose us",
            "_rank": 0 if "shipyard" in priced else 1,
        })
    return ideas


def _reserve(snap: dict, node: str) -> dict:
    damaged = sum(1 for a in (snap.get("assemblies") or {}).values()
                  if isinstance(a, dict) and a.get("node_id") == node
                  and (_f(a.get("health"), 1.0) or 0.0) < DAMAGED_HEALTH)
    return {c: q * damaged for c, q in REPAIR_RESERVE.items()}, damaged


def _sell_ideas(snap: dict, book: dict, owners: dict) -> list[dict]:
    me = snap.get("company_id")
    orders = [o for o in (book.get("orders") or []) if isinstance(o, dict) and o.get("company_id") != me]
    resting = {(o.get("node_id"), o.get("commodity")) for o in (snap.get("resting_orders") or []) if isinstance(o, dict)
               and o.get("side") == "sell"}
    ideas = []
    for node, inv in (snap.get("inventories") or {}).items():
        if not isinstance(inv, dict):
            continue
        reserve, damaged = _reserve(snap, node)
        for com, qty in inv.items():
            qty = _f(qty, 0.0) or 0.0
            if com in PROPELLANTS or (node, com) in resting:
                continue
            surplus = round(qty - reserve.get(com, 0.0), 3)
            if surplus < 0.1:
                continue
            same = [o for o in orders if o.get("node_id") == node and o.get("commodity") == com]
            bids = sorted((_f(o.get("limit_price"), 0) for o in same if o.get("side") == "buy"), reverse=True)
            asks = sorted(_f(o.get("limit_price"), 0) for o in same if o.get("side") == "sell")
            if bids:
                price, how = bids[0], f"best bid {bids[0]:.0f} (fills next clearing)"
            elif asks:
                price, how = round(asks[0] * 0.99, 2), f"no bids; asks {[round(x) for x in asks[:4]]} -> undercut 1%"
            else:
                continue  # no price reference in the book
            ideas.append({
                "idea": f"Sell {surplus:g} t surplus {com} at {node} on the P2P book",
                "est_usd_per_tick": None,
                "est_usd_total": round(surplus * price * (1 - CLEARING_FEE), 2),
                "evidence": f"hold {qty:.2f} t, reserve {reserve.get(com, 0.0):.2f} t for {damaged} damaged asset(s); {how}",
                "owner_department": _owner("post_market_order", owners),
                "action": {"kind": "post_market_order", "node_id": node, "commodity": com, "side": "sell",
                           "limit_price": price, "quantity": surplus, "ttl_ticks": 240},
                "risks": ("no bids: may rest unfilled, stock in custody is escrowed" if not bids else "fills at uniform clearing price") +
                         ("; metals may be feedstock for our own parts fabrication" if com == "metals" else ""),
                "_rank": 2,
            })
    return ideas


def _rfp_ideas(snap: dict, rfps: dict, tick: Optional[int], owners: dict) -> list[dict]:
    ideas = []
    for r in rfps.get("rfps") or []:
        if not isinstance(r, dict) or r.get("my_bid") is not None:
            continue
        dl = r.get("bid_deadline_tick")
        if tick is not None and dl is not None and int(dl) <= tick:
            continue
        payout = _f(r.get("payout"), 0.0) or 0.0
        ask = round(payout * 0.9, 2)
        ideas.append({
            "idea": f"Bid RFP {r.get('id')} ({r.get('kind')} -> {r.get('target_node')})",
            "est_usd_per_tick": None, "est_usd_total": ask,
            "evidence": f"payout ceiling {payout:.0f}, bids so far {r.get('bid_count')}, bid deadline {dl}, deliver by {r.get('deadline_tick')}",
            "owner_department": _owner("submit_rfp_bid", owners),
            "action": {"kind": "submit_rfp_bid", "rfp_id": r.get("id"), "ask_payout": ask},
            "risks": f"10% bond ({ask * 0.1:.0f}) forfeited on default; only bid if Launch/Ops can deliver",
            "_rank": 3,
        })
    return ideas


def _pad_ideas(snap: dict, listings: dict, owners: dict) -> list[dict]:
    me = snap.get("company_id")
    ideas = []
    lst = [x for x in (listings.get("listings") or []) if isinstance(x, dict)]
    peers = [(_f(l.get("peering_fee_usd")), l.get("peered_provider")) for l in (snap.get("node_links") or {}).values()
             if isinstance(l, dict) and l.get("peered_provider") and l.get("peered_provider") != me]
    peer_fees = sorted(p for p, _ in peers if p)
    for sp, pad in (snap.get("earth_pads") or {}).items():
        if not isinstance(pad, dict):
            continue
        rivals_here = sorted({x.get("company_id") for x in lst if x.get("node_id") == sp and x.get("company_id") != me})
        rival_launch = sorted(_f(x.get("unit_price"), 0) for x in lst
                              if x.get("service_kind") == "launch_rideshare" and x.get("company_id") != me and x.get("unit_price"))
        why = []
        if not rivals_here:
            why.append(f"no rival lists anything at {sp}: rivals launch from their own home pads, and rival rockets "
                       "only auto-lease a pad at the spaceport they launch from")
        if rival_launch:
            why.append(f"rival pad prices {[round(p) for p in rival_launch[:5]]} vs ours {pad.get('launch_fee_usd')}")
        dish = _f(pad.get("dish_peering_fee_usd"))
        if peer_fees and dish and dish > peer_fees[0]:
            why.append(f"rival dish peering at {peer_fees[0]:.0f}/pass (we even pay it) undercuts our {dish:.0f}")
        new_dish = round(peer_fees[0] * 0.9, 2) if peer_fees and dish and dish > peer_fees[0] else dish
        ideas.append({
            "idea": f"Earth pad {sp} tariff earns nothing - reprice dish peering",
            "est_usd_per_tick": round((new_dish or 0) * 0.25, 2) or None,
            "est_usd_total": None,
            "evidence": "; ".join(why) or "pad is public but no evidence of use",
            "owner_department": _owner("set_earth_pad_tariff", owners),
            "action": {"kind": "set_earth_pad_tariff", "spaceport_id": sp, "public_access": True,
                       "launch_fee_usd": pad.get("launch_fee_usd"), "dish_peering_fee_usd": new_dish},
            "risks": "launch fees cannot attract rivals not homed here; dish revenue depends on rivals' max_auto_relay_fee",
            "_rank": 4,
        })
    return ideas


# ------------------------------------------------------------------ public
def revenue_opportunities(store, state) -> list[dict]:
    snap = _snapshot(store, state)
    if not snap:
        return []
    owners = _owners()
    tick = _tick(snap, state)
    rfps, listings, book = _market(store, state, "rfps"), _market(store, state, "listings"), _market(store, state, "orderbook")
    ideas = (_tariff_ideas(snap, rfps, listings, owners) + _sell_ideas(snap, book, owners)
             + _rfp_ideas(snap, rfps, tick, owners) + _pad_ideas(snap, listings, owners))
    left = max(0, MATCH_END_TICK - (tick or 0))
    ideas.sort(key=lambda i: (i["_rank"] > 1, -_value(i, left), i["_rank"]))
    for n, i in enumerate(ideas, 1):
        i.pop("_rank", None)
        i["rank"] = n
    return ideas


def revenue_text(store, state) -> str:
    try:
        ideas = revenue_opportunities(store, state)
    except Exception:
        return ""
    if not ideas:
        return ""
    parts = []
    for i in ideas[:4]:
        v = i.get("est_usd_total")
        est = f"~${v:,.0f}" if v else (f"~${i['est_usd_per_tick']:,.0f}/tick" if i.get("est_usd_per_tick") else "?")
        parts.append(f"{i['rank']}. {i['idea']} [{est}, {i['owner_department']}]")
    return ("REVENUE IDEAS: " + " | ".join(parts))[:599]


def revenue_tools(ctx) -> list:
    from .tools import ToolSpec, _schema, _wrap

    def run(_a):
        return {"ideas": revenue_opportunities(ctx.store, ctx.state)}
    return [ToolSpec("revenue_opportunities",
                     "Ranked untapped revenue ideas with ready-to-submit action JSON: utility tariffs on our "
                     "shipyard/beamer/relay (priced under rival tariffs at the node), P2P sell orders for surplus "
                     "inventory (repair reserve kept), open RFPs, and why our Earth pad earns nothing. Read-only.",
                     _schema(), _wrap(run))]
