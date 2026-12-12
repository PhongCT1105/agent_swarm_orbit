"""Read-only tools for the planner.  Every handler returns JSON-serialisable data of at most
``MAX_TOOL_CHARS`` characters of JSON; failures come back as ``{"error": ...}`` data, never raise."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..astro.kepler import Ephemeris
from ..astro.launch import solve_azimuth as _solve_azimuth
from ..astro.transfer import porkchop
from ..twin.vm import validate as _vm_validate
from .digest import MATCH_END_TICK, asset_metrics
from .state import DOC_PATHS, MARKET_SOURCES, GameState

MAX_TOOL_CHARS = 20_000
_TRUNC_RESERVE = 1_200
DOC_CHUNK_CHARS = 15_000


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict      # JSON Schema, additionalProperties False
    handler: Callable[[dict], Any]


# ------------------------------------------------------------------ helpers
def _dumps(x: Any) -> str:
    return json.dumps(x, default=str)  # default separators: the larger of the usual encodings


def fit_json(obj: Any, limit: int = MAX_TOOL_CHARS) -> Any:
    """Return a JSON-serialisable version of ``obj`` whose JSON is at most ``limit`` chars.

    Lists keep their leading items, dicts their leading keys (large values are shrunk
    recursively); what was dropped is reported in-band."""
    text = _dumps(obj)
    if len(text) <= limit:
        return json.loads(text)
    out: Any
    if isinstance(obj, (list, tuple)):
        items, used = [], 120
        for it in obj:
            n = len(_dumps(it)) + 2
            if used + n <= limit:
                items.append(json.loads(_dumps(it)))
                used += n
            elif not items and limit - used > 400:
                items.append(fit_json(it, limit - used))
                break
            else:
                break
        out = {"truncated": True, "total_items": len(obj), "shown_items": len(items), "items": items}
    elif isinstance(obj, dict):
        out, omitted, used = {}, [], 2 + _TRUNC_RESERVE
        for k, v in obj.items():
            ks = str(k)
            kl = len(_dumps(ks)) + 2
            n = kl + len(_dumps(v))
            if used + n <= limit:
                out[ks] = json.loads(_dumps(v))
                used += n
            elif isinstance(v, (dict, list, tuple)) and limit - used - kl > 400:
                sub = fit_json(v, limit - used - kl)
                out[ks] = sub
                used += kl + len(_dumps(sub))
            else:
                omitted.append(ks)
        if omitted:
            out["_truncated"] = {"omitted_count": len(omitted), "omitted_keys": [k[:40] for k in omitted[:20]]}
    else:
        out = _preview(text, limit)
    if len(_dumps(out)) > limit:  # last-resort guard
        out = _preview(text, limit)
    return out


def _preview(text: str, limit: int) -> dict:
    """Head of ``text`` as a string field, shortened until its escaped JSON fits ``limit``."""
    n = limit - 100
    while True:
        out = {"truncated": True, "preview": text[:max(0, n)]}
        size = len(_dumps(out))
        if size <= limit or n <= 0:
            return out
        n -= size - limit + 16


def _schema(properties: Optional[dict] = None, required: Optional[list] = None) -> dict:
    s: dict = {"type": "object", "properties": properties or {}, "additionalProperties": False}
    if required:
        s["required"] = required
    return s


def _int(args: dict, key: str, default: Optional[int], lo: Optional[int] = None, hi: Optional[int] = None):
    v = args.get(key, default)
    if v is None:
        return None
    v = int(v)
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _wrap(fn: Callable[[dict], Any]) -> Callable[[dict], Any]:
    def handler(args: dict) -> Any:
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return {"error": "tool input must be a JSON object"}
        try:
            return fit_json(fn(args))
        except Exception as e:  # tool failures are data for the model, not crashes
            return {"error": f"{type(e).__name__}: {e}"[:2000]}
    return handler


def _require(args: dict, *keys: str) -> None:
    missing = [k for k in keys if args.get(k) in (None, "")]
    if missing:
        raise ValueError(f"missing required field(s): {', '.join(missing)}")


def economics(capex_usd: float, revenue_per_tick: float, wear_per_tick: float, remaining_ticks: int,
              repair_cost_per_25pct: Optional[float] = None, start_health: float = 1.0) -> dict:
    """Unit economics of one asset that wears down to the 5% wreck threshold."""
    capex, rev, wear = float(capex_usd), float(revenue_per_tick), max(0.0, float(wear_per_tick))
    remaining = max(0, int(remaining_ticks))
    usable = max(0.0, float(start_health) - 0.05)
    life_no_repair = remaining if wear <= 0 else min(remaining, int(math.floor(usable / wear)))
    payback = math.ceil(capex / rev) if rev > 0 else None
    out = {"lifetime_ticks": life_no_repair, "gross_revenue": round(rev * life_no_repair, 2),
           "net": round(rev * life_no_repair - capex, 2), "payback_ticks": payback,
           "pays_back_within_lifetime": payback is not None and payback <= life_no_repair,
           "wear_limited": wear > 0 and usable / wear < remaining}
    if repair_cost_per_25pct is not None and wear > 0:
        repairs = wear * remaining / 0.25
        repair_cost = repairs * float(repair_cost_per_25pct)
        net_rep = rev * remaining - capex - repair_cost
        out["with_repairs"] = {"lifetime_ticks": remaining, "repairs_needed": round(repairs, 2),
                               "repair_cost": round(repair_cost, 2), "gross_revenue": round(rev * remaining, 2),
                               "net": round(net_rep, 2)}
        out["repair_is_better"] = net_rep > out["net"]
    return out


# -------------------------------------------------------------- the tools
def build_read_tools(state: GameState, memory) -> list[ToolSpec]:
    def now_tick() -> int:
        t = state.tick()
        return int(t) if t is not None else 0

    def market_or_live(source: str, **kw) -> Optional[dict]:
        data = state.market(source)
        if data is not None:
            return data
        live = {"macro": lambda: state.client.market_macro(), "leaderboard": lambda: state.client.leaderboard(),
                "rfps": lambda: state.client.rfps(), "listings": lambda: state.client.listings(),
                "orderbook": lambda: state.client.orderbook(kw.get("node_id"), kw.get("commodity"))}[source]
        return live()

    def company_id() -> Optional[str]:
        snap = state.cached_snapshot() or {}
        return snap.get("company_id") or (snap.get("score") or {}).get("company_id")

    # ---- get_state
    STATE_KEYS = ("company_id", "name", "score", "escrowed_cash", "credit_debt", "assemblies", "inventories",
                  "earth_pads", "command_queue", "transits", "earth_transfers", "recent_flights", "p2p_contracts",
                  "resting_orders", "payload_kits", "flight_software", "site_autonomy_programs", "node_links",
                  "dsn_downlink_fee_charged")

    def get_state(a: dict) -> Any:
        snap = state.snapshot() or {}
        sections = a.get("sections")
        if sections:
            known = {k: snap[k] for k in sections if k in snap}
            return {"snapshot_tick": snap.get("tick"), "sections": known,
                    "unknown_sections": [k for k in sections if k not in snap]}
        pulse = dict(state.pulse() or {})
        pulse.pop("assemblies", None)
        assets = {aid: {k: d.get(k) for k in ("label", "node_id", "health", "bus_temp_k", "power_ratio",
                                               "battery_kwh", "fuel_t", "has_fault", "in_transit", "link_tier",
                                               "tick")}
                  for aid, d in state.asset_latest().items()}
        out = {"tick": state.tick(), "ticks_left": MATCH_END_TICK - now_tick(), "cash": state.cash(),
               "pulse": pulse, "assets": assets, "snapshot_tick": snap.get("tick")}
        out.update({k: snap[k] for k in STATE_KEYS if k in snap})
        out["other_snapshot_sections"] = sorted(k for k in snap if k not in STATE_KEYS and k != "tick")
        return out

    # ---- get_market
    def get_market(a: dict) -> Any:
        source = a.get("source") or "macro"
        if source not in MARKET_SOURCES:
            raise ValueError(f"source must be one of {MARKET_SOURCES}")
        data = market_or_live(source, node_id=a.get("node_id"), commodity=a.get("commodity")) or {}
        if source == "macro":
            sectors = data.get("sectors") or (data.get("macro_economy") or {}).get("sectors") or {}
            return {"tick": data.get("tick"), "sectors": sectors,
                    "clearing_fee_bps": data.get("clearing_fee_bps")}
        if source == "orderbook":
            data = {k: v for k, v in data.items() if k != "macro_economy"}
            for key in ("orders", "recent_trades"):
                rows = data.get(key) or []
                if a.get("node_id"):
                    rows = [r for r in rows if r.get("node_id") == a["node_id"]]
                if a.get("commodity"):
                    rows = [r for r in rows if r.get("commodity") == a["commodity"]]
                data[key] = rows
        return data

    # ---- get_catalog
    def get_catalog(a: dict) -> Any:
        cat = state.catalog()
        section = a.get("section")
        if not section or section not in cat:
            return {"error": f"unknown section {section!r}" if section else "section is required",
                    "sections": {k: (f"list[{len(v)}]" if isinstance(v, list) else
                                     f"dict[{len(v)}]" if isinstance(v, dict) else v) for k, v in cat.items()}}
        val = cat[section]
        ident, flt = a.get("id"), a.get("filter")
        if isinstance(val, list):
            entries = val
            if ident:
                entries = [e for e in entries if isinstance(e, dict) and ident in (e.get("id"), e.get("name"))]
            if flt:
                f = str(flt).lower()
                entries = [e for e in entries if f in _dumps(e).lower()]
            if not ident and not flt and len(_dumps(val)) > MAX_TOOL_CHARS:
                return {"section": section, "count": len(val),
                        "hint": "too large to show whole: pass id or filter for full entries",
                        "index": [{"id": e.get("id"), "name": e.get("name")} if isinstance(e, dict) else e
                                  for e in val]}
            return {"section": section, "count": len(entries), "entries": entries}
        if isinstance(val, dict):
            if ident:
                if ident not in val:
                    return {"error": f"id {ident!r} not in section {section}", "keys": list(val)[:200]}
                return {"section": section, "id": ident, "entry": val[ident]}
            if flt:
                f = str(flt).lower()
                return {"section": section,
                        "entries": {k: v for k, v in val.items() if f in k.lower() or f in _dumps(v).lower()}}
            if len(_dumps(val)) > MAX_TOOL_CHARS:
                return {"section": section, "hint": "too large to show whole: pass id (a key) or filter",
                        "keys": list(val)}
            return {"section": section, "entry": val}
        return {"section": section, "value": val}

    # ---- events / receipts / assets
    def get_events(a: dict) -> Any:
        since = _int(a, "since_tick", max(0, now_tick() - 100), 0)
        return {"since_tick": since, "events": state.events(since, a.get("category"),
                                                            _int(a, "limit", 50, 1, 200))}

    def get_receipts(a: dict) -> Any:
        since = _int(a, "since_tick", max(0, now_tick() - 100), 0)
        rows = state.receipts(since, _int(a, "limit", 50, 1, 200))
        if a.get("only_failed"):
            rows = [r for r in rows if not r.get("ok")]
        return {"since_tick": since, "receipts": rows}

    SERIES_KEYS = ("tick", "health", "bus_temp_k", "power_ratio", "battery_kwh", "fuel_t", "node_id",
                   "has_fault", "in_transit")

    def get_asset_history(a: dict) -> Any:
        _require(a, "assembly_id")
        series = state.asset_series(a["assembly_id"], _int(a, "limit", 100, 1, 500))
        if not series:
            return {"error": f"no telemetry for {a['assembly_id']}", "known": sorted(state.asset_latest())}
        flights = state.store.flights(a["assembly_id"], 10)
        return {"assembly_id": a["assembly_id"], "label": series[-1].get("label"),
                "metrics": asset_metrics(series), "flights": flights,
                "series": [{k: s.get(k) for k in SERIES_KEYS} for s in series]}

    # ---- market-ish
    LB_KEYS = ("name", "company_id", "net_economic_value", "cash", "physical_off_earth_assets_value",
               "beamed_power_revenue_usd", "orbital_compute_revenue_usd", "utility_revenue", "rfp_wins",
               "contracts_completed", "reliability_score", "assembly_count", "rud_count",
               "earth_orbit_achieved", "booster_recovered_count", "vacuum_shipyard_deployed")

    def get_leaderboard(a: dict) -> Any:
        data = market_or_live("leaderboard") or {}
        rows = data.get("leaderboard") or []
        compact = [{"rank": r.get("rank"), **{k: (r.get("score") or {}).get(k) for k in LB_KEYS}} for r in rows]
        me = a.get("company_id") or company_id()
        return {"tick": data.get("tick"), "companies": len(compact),
                "top": compact[:_int(a, "limit", 10, 1, 60)],
                "us": next((r for r in compact if me and r.get("company_id") == me), None)}

    def get_rfps(a: dict) -> Any:
        data = market_or_live("rfps") or {}
        return {"tick": data.get("tick"), "rfps": data.get("rfps") or [],
                "consortiums": data.get("consortiums") or [], "public_utilities": data.get("public_utilities") or []}

    def get_listings(a: dict) -> Any:
        data = market_or_live("listings") or {}
        rows = data.get("listings") or []
        if a.get("service_kind"):
            rows = [r for r in rows if r.get("service_kind") == a["service_kind"]]
        if a.get("node_id"):
            rows = [r for r in rows if r.get("node_id") == a["node_id"]]
        return {"tick": data.get("tick"), "count": len(rows), "listings": rows}

    def get_comms(a: dict) -> Any:
        return state.client.comms(_int(a, "since_tick", None, 0))

    def get_contracts(a: dict) -> Any:
        return state.client.contracts()

    # ---- docs & schema
    def read_docs(a: dict) -> Any:
        _require(a, "name")
        text = state.doc(a["name"])
        query = a.get("query")
        if query:
            q = str(query).lower()
            paras = re.split(r"\n\s*\n", text)
            hits = [p.strip() for p in paras if q in p.lower()]
            return {"name": a["name"], "query": query, "matches": len(hits), "sections": hits[:30]}
        offset = _int(a, "offset", 0, 0)
        chunk = text[offset:offset + DOC_CHUNK_CHARS]
        nxt = offset + DOC_CHUNK_CHARS
        return {"name": a["name"], "total_chars": len(text), "offset": offset, "text": chunk,
                "next_offset": nxt if nxt < len(text) else None}

    def get_action_schema(a: dict) -> Any:
        sch = state.schema()
        actions = sch.get("actions") or []
        kind = a.get("kind")
        if not kind:
            return {"version": sch.get("version"), "count": len(actions),
                    "actions": [{"kind": x.get("kind"), "required": x.get("required"),
                                 "notes": str(x.get("notes") or "")[:140]} for x in actions]}
        entry = next((x for x in actions if x.get("kind") == kind), None)
        if entry is None:
            return {"error": f"unknown action kind {kind!r}", "kinds": [x.get("kind") for x in actions]}
        blob = _dumps(entry)
        types = {k: v for k, v in (sch.get("types") or {}).items() if re.search(rf"\b{re.escape(k)}\b", blob)}
        enums = {k: v for k, v in (sch.get("enums") or {}).items() if k in blob.lower()}
        return {"action": entry, "referenced_types": types, "related_enums": enums}

    # ---- astro / VM / economics
    def solve_azimuth(a: dict) -> Any:
        _require(a, "target_node")
        sp_id = a.get("spaceport_id") or (state.pulse() or {}).get("home_spaceport_id") \
            or (state.cached_snapshot() or {}).get("home_spaceport_id")
        if not sp_id:
            raise ValueError("spaceport_id is required (home spaceport unknown)")
        sp = next((s for s in state.catalog().get("earth_spaceports") or [] if s.get("id") == sp_id), None)
        if sp is None:
            raise ValueError(f"unknown spaceport {sp_id!r}")
        sol = _solve_azimuth(sp, a["target_node"], a.get("target_inc_deg"), a.get("alt_km"))
        return sol.as_dict()

    def plan_transfer(a: dict) -> Any:
        _require(a, "from_node", "to_node")
        start = _int(a, "start_tick", now_tick(), 0)
        window = _int(a, "window_ticks", 60, 0, 240)
        eph = Ephemeris(state.catalog())
        plan = porkchop(eph, a["from_node"], a["to_node"], start, window_ticks=window,
                        tick_step=max(1, window // 60), max_dv_kms=a.get("max_dv_kms"),
                        max_tof_hours=a.get("max_tof_hours"))
        if plan is None:
            return {"feasible": False, "from_node": a["from_node"], "to_node": a["to_node"], "start_tick": start,
                    "window_ticks": window}
        return {"feasible": True, **plan.as_dict()}

    def validate_program(a: dict) -> Any:
        _require(a, "source")
        problems = _vm_validate(str(a["source"]), a.get("entry") or "step")
        return {"ok": not problems, "problems": problems, "bytes": len(str(a["source"]).encode())}

    def economics_tool(a: dict) -> Any:
        _require(a, "capex_usd", "revenue_per_tick", "wear_per_tick", "remaining_ticks")
        return economics(a["capex_usd"], a["revenue_per_tick"], a["wear_per_tick"], a["remaining_ticks"],
                         a.get("repair_cost_per_25pct"), a.get("start_health", 1.0))

    S, I, N, B = {"type": "string"}, {"type": "integer"}, {"type": "number"}, {"type": "boolean"}
    specs = [
        ("get_state", "Current company state: tick, cash, latest pulse, every assembly's latest telemetry, and the "
         "cached compact snapshot (score, inventories, pads, queue, transits, contracts...). Served from cache; the "
         "metered compact pull happens at most once per 9 ticks. Pass `sections` to read other snapshot keys "
         "(e.g. blueprints, company, space_catalog).",
         _schema({"sections": {"type": "array", "items": S, "description": "snapshot keys to return"}}), get_state),
        ("get_market", "Latest market snapshot. source=macro gives sector clearing prices and saturation; orderbook "
         "can be filtered by node_id/commodity.",
         _schema({"source": {"type": "string", "enum": list(MARKET_SOURCES)}, "node_id": S, "commodity": S}),
         get_market),
        ("get_catalog", "Look up the static game catalog by section (nodes, modules, earth_spaceports, recipes, "
         "spot_prices_by_hub, processes, ...). Give `id` for one entry or `filter` (substring) for matches; never "
         "returns the whole catalog.",
         _schema({"section": S, "id": S, "filter": S}, ["section"]), get_catalog),
        ("get_events", "Company events (alerts, faults, impacts, milestones) since a tick, optionally by category.",
         _schema({"since_tick": I, "category": S, "limit": I}), get_events),
        ("get_receipts", "Action receipts (the only proof an action took effect) since a tick.",
         _schema({"since_tick": I, "limit": I, "only_failed": B}), get_receipts),
        ("get_asset_history", "Telemetry history of one assembly (health, bus temperature, power...) with measured "
         "wear per tick, ticks until 5% health, and recent flights.",
         _schema({"assembly_id": S, "limit": I}, ["assembly_id"]), get_asset_history),
        ("get_leaderboard", "Leaderboard: top companies by NEV and our own row.",
         _schema({"limit": I, "company_id": S}), get_leaderboard),
        ("get_rfps", "Open RFPs, consortiums and public utilities (with tariffs).", _schema(), get_rfps),
        ("get_listings", "Peer-to-peer service listings, optionally filtered by service_kind or node_id.",
         _schema({"service_kind": S, "node_id": S}), get_listings),
        ("get_comms", "Public comms / messages since a tick (live, free GET).", _schema({"since_tick": I}),
         get_comms),
        ("get_contracts", "Our peer-to-peer contracts (live, free GET).", _schema(), get_contracts),
        ("read_docs", "Read the official game docs (skill, protocol, actions, physics, flight-vm). Use `query` to "
         "get only matching paragraphs, or `offset` to page through.",
         _schema({"name": {"type": "string", "enum": list(DOC_PATHS)}, "query": S, "offset": I}, ["name"]),
         read_docs),
        ("get_action_schema", "Action schema from /v1/schema: without `kind` lists every action kind with its "
         "required fields; with `kind` returns the full field spec and referenced types.",
         _schema({"kind": S}), get_action_schema),
        ("solve_azimuth", "Best launch azimuth from an Earth spaceport (default: home) to a target node, with the "
         "plane-change penalty and rotational assist.",
         _schema({"target_node": S, "spaceport_id": S, "target_inc_deg": N, "alt_km": N}, ["target_node"]),
         solve_azimuth),
        ("plan_transfer", "Cheapest (depart_tick, tof_hours) transfer between two nodes over a departure window "
         "(porkchop search, window_ticks <= 240).",
         _schema({"from_node": S, "to_node": S, "start_tick": I, "window_ticks": I, "max_dv_kms": N,
                  "max_tof_hours": N}, ["from_node", "to_node"]), plan_transfer),
        ("validate_program", "Check flight/site-autonomy VM source compiles on the server (entry def step(telem, "
         "mem)); returns the problems found.",
         _schema({"source": S, "entry": S}, ["source"]), validate_program),
        ("economics", "Unit economics of an asset that wears to the 5% wreck threshold: lifetime_ticks, "
         "gross_revenue, net (after capex), payback_ticks; with repair_cost_per_25pct also the repaired case.",
         _schema({"capex_usd": N, "revenue_per_tick": N, "wear_per_tick": N, "repair_cost_per_25pct": N,
                  "remaining_ticks": I, "start_health": N},
                 ["capex_usd", "revenue_per_tick", "wear_per_tick", "remaining_ticks"]), economics_tool),
    ]
    return [ToolSpec(name, desc, schema, _wrap(fn)) for name, desc, schema, fn in specs]


def select_tools(tools: list[ToolSpec], names: list[str]) -> list[ToolSpec]:
    """Subset of ``tools`` in the order of ``names``; KeyError on an unknown name."""
    by_name = {t.name: t for t in tools}
    missing = [n for n in names if n not in by_name]
    if missing:
        raise KeyError(f"unknown tool(s): {', '.join(missing)}")
    return [by_name[n] for n in names]
