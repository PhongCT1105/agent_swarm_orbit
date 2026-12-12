"""Field supervisors: agents spawned from live state, one per orbit node where we hold hardware and one
per vehicle in flight.

Each supervisor is a small, cheap department (low effort) that watches only its own assets, may make
routine adjustments to them (``set_policy`` — duty cycle / power — scoped in code to its assemblies) and
writes a status report memo to Fleet Operations, Engineering and the CEO every time it runs. The set of
supervisors is recomputed every tick: a new orbit or a new flight creates one, a node we leave retires it.
"""
from __future__ import annotations

from typing import Dict, Iterable, List

from .org import Department

SUP_READ_TOOLS = ("repair_plan", "pending_handoffs", "site_report", "get_asset_history", "thermal_power_check", "get_events", "get_signals", "get_receipts",
                  "get_forecast", "get_action_schema")
SUP_CADENCE_TICKS = 20
SUP_LLM_CAP_USD = 4.0

_SKILLS = ("Thermal: runaway above 395 K costs -28% health per tick; keep the bus inside 238-345 K by lowering "
           "set_policy duty_cycle (0.0-1.0) before 345 K and restoring it once cool. Health <= 5% is a wreck worth "
           "~0. Wear erodes NEV every tick (value ~ health). Off-Earth repair needs a co-located Fabricator, "
           "ShipyardCore or FrameMobile; if health trends toward 50% with no repair asset at your node, say so "
           "early in your report so Engineering/Launch can send one. Commands to assets out of ground contact are "
           "queued by the server: do not resend them.")


LOCAL_FIRST = ("CONTROL LOCALLY FIRST: you are the manager of this site. Start every run with site_report. Fix "
               "what you can yourself (set_policy on your assets: duty cycle / power) and keep watching. Escalate only "
               "what needs capital, another department's actions or a strategic choice, and when you escalate give a "
               "concrete recommendation (the exact action JSON and who owns it) so the receiving department can act "
               "in one step. Do not escalate things you already handled; report them as handled.")


def _report_rule(scope: str) -> str:
    return (f"Every run, post ONE report memo with post_memo to 'ops' (copy the key facts to 'ceo' only if action is "
            f"needed from leadership, and to 'engineering' for design problems): per asset in your {scope} give health, "
            "bus temperature and trend, power ratio, wear per tick, ticks until 50% and until 5% health at the current "
            "rate, revenue contribution if known, actions you took, and what you need from other departments. Keep it "
            "under 900 characters and factual. Then call finish.")


def node_supervisor(node: str, assets: List[dict]) -> Department:
    ids = frozenset(str(a.get("assembly_id")) for a in assets if a.get("assembly_id"))
    labels = ", ".join(f"{a.get('assembly_id')} ({a.get('label')})" for a in assets)
    return Department(
        key=f"sup:{node}", name=f"Orbit Supervisor {node}",
        mission=(f"You are the resident supervisor for our hardware at {node}: {labels}. Keep it alive and productive: "
                 "watch health, temperature, power and wear; throttle with set_policy to prevent overheating; detect "
                 "anomalies early. " + LOCAL_FIRST + " " + _report_rule("node")),
        skills=_SKILLS, owned_actions=frozenset({"set_policy"}), read_tools=SUP_READ_TOOLS, effort="low",
        cadence_ticks=SUP_CADENCE_TICKS, petty_cash_per_cycle=1.0, llm_cap_usd=SUP_LLM_CAP_USD,
        wake_on_alert=True, scope_assets=ids)


def flight_supervisor(asset: dict) -> Department:
    aid = str(asset.get("assembly_id"))
    return Department(
        key=f"flt:{aid}", name=f"Flight Supervisor {aid}",
        mission=(f"You supervise vehicle {aid} ({asset.get('label')}) while it is in transit "
                 f"(from {asset.get('node_id')}). Track its flight events and receipts, fuel remaining, health and "
                 "temperature; flag anything that threatens arrival or the payload, and tell Launch exactly what to do "
                 "on arrival (deploy, next leg, refuel). " + LOCAL_FIRST + " " + _report_rule("flight")),
        skills=_SKILLS, owned_actions=frozenset({"set_policy"}), read_tools=SUP_READ_TOOLS, effort="low",
        cadence_ticks=10, petty_cash_per_cycle=1.0, llm_cap_usd=SUP_LLM_CAP_USD, wake_on_alert=True,
        scope_assets=frozenset({aid}))


def spaceport_manager(node: str, assets: List[dict]) -> Department:
    ids = frozenset(str(a.get("assembly_id")) for a in assets if a.get("assembly_id"))
    labels = ", ".join(f"{a.get('assembly_id')} ({a.get('label')})" for a in assets) or "(no vehicles on the pad)"
    return Department(
        key=f"sup:{node}", name=f"Spaceport Manager {node}",
        mission=(f"You manage our home spaceport {node}: vehicles and hardware here ({labels}), payload kits stowed on "
                 "the ground, propellant on board, the launch pad and its public tariff, and the local weather. "
                 "Report the launch weather window (clearance, wind shear, ticks to next clear) in real minutes (the "
                 "digest TIMING line converts ticks), what is ready to fly and what is missing for the next launch "
                 "(flight software bound, fuel, kits, stand-tested program), idle hardware that is wearing or tying up "
                 "money, and pad fee income. Tell Launch the moment a ready vehicle has a GO weather window. "
                 + LOCAL_FIRST + " " + _report_rule("spaceport")),
        skills=_SKILLS + " Weather: launches need clearance 'clear'; scrubs are reported with next_clear_eta_ticks; "
               "never recommend weather_override. Earth-built hardware counts 0.8x in NEV the moment it is bought, so "
               "idle kits and vehicles are value parked, not lost; propellant loaded is sunk once launched.",
        owned_actions=frozenset({"set_policy"}), read_tools=SUP_READ_TOOLS + ("launch_window", "preflight_checklist"),
        effort="low", cadence_ticks=SUP_CADENCE_TICKS, petty_cash_per_cycle=1.0, llm_cap_usd=SUP_LLM_CAP_USD,
        wake_on_alert=True, scope_assets=ids)


def build_supervisors(assets: Iterable[dict], home_prefix: str = "earth",
                      home_node: str | None = None) -> Dict[str, Department]:
    """Supervisors for the live fleet: one per off-Earth node with healthy-or-salvageable hardware, one per
    vehicle in transit. Earth-side assets are left to the departments."""
    by_node: Dict[str, List[dict]] = {}
    sups: Dict[str, Department] = {}
    assets_list = list(assets)
    for a in assets_list:
        if not isinstance(a, dict):
            continue
        if (a.get("health") or 0) <= 0.05:
            continue  # wrecks need no supervisor
        if a.get("in_transit"):
            d = flight_supervisor(a)
            sups[d.key] = d
            continue
        node = str(a.get("node_id") or "")
        if not node or node.startswith(home_prefix):
            continue
        by_node.setdefault(node, []).append(a)
    for node, lst in by_node.items():
        d = node_supervisor(node, lst)
        sups[d.key] = d
    if home_node:
        home_assets = [a for a in assets_list if isinstance(a, dict) and a.get("node_id") == home_node
                       and not a.get("in_transit") and (a.get("health") or 0) > 0.05]
        d = spaceport_manager(home_node, home_assets)
        sups[d.key] = d
    return sups


# --------------------------------------------------------------------------- site report
def site_report(state, node: str, launch_planner=None, signals=None) -> dict:
    """Deterministic situation report for one site (orbit node or spaceport): weather, assets, kits, money,
    hazards, recent receipts and signals. Never raises on missing data."""
    out: dict = {"node": node, "tick": None}
    try:
        out["tick"] = state.tick()
    except Exception:
        pass
    pulse = {}
    try:
        pulse = state.pulse() or {}
    except Exception:
        pass
    w = pulse.get("home_weather") or {}
    if w and (w.get("spaceport_id") == node or node.startswith("earth")):
        out["weather"] = {k: w.get(k) for k in ("spaceport_id", "clearance", "wind_shear_ms", "cloud_cover",
                                                  "lightning_risk", "next_clear_eta_ticks")}
    assets = {}
    try:
        assets = state.asset_latest() or {}
    except Exception:
        pass
    here = []
    ids = set()
    for aid, a in assets.items():
        if a.get("node_id") != node:
            continue
        ids.add(aid)
        here.append({k: a.get(k) for k in ("assembly_id", "label", "health", "bus_temp_k", "power_ratio", "fuel_t",
                                          "battery_kwh", "in_transit", "has_fault", "link_tier", "tick")})
    out["assets"] = here
    if launch_planner is not None:
        try:
            uniq = {k.get("id"): k for k in launch_planner.kits().values() if k.get("node") == node}
            out["kits_here"] = list(uniq.values())
        except Exception:
            pass
    try:
        cat = state.catalog() or {}
        nd = next((n for n in cat.get("nodes") or [] if n.get("id") == node), None)
        if nd:
            out["hazards"] = {k: nd.get(k) for k in ("collision_risk_pct", "debris_t", "kind", "altitude_km",
                                                     "inclination_deg") if k in nd}
    except Exception:
        pass
    money = {"cash": pulse.get("cash"), "beamed_revenue_total": pulse.get("beamed_power_revenue_usd"),
             "compute_revenue_total": pulse.get("orbital_compute_revenue_usd")}
    try:
        rows = state.store.conn.execute(
            "SELECT tick, data FROM packets WHERE kind='telemetry_pulse' ORDER BY rowid DESC LIMIT 200").fetchall()
        import json as _json
        pts = [(r["tick"], _json.loads(r["data"])) for r in rows]
        if len(pts) >= 2:
            t1, d1 = pts[0]
            old = next(((t, d) for t, d in pts if t <= t1 - 50), pts[-1])
            dt = max(1, t1 - old[0])
            for key, name in (("beamed_power_revenue_usd", "beamed_revenue_per_tick"),
                              ("orbital_compute_revenue_usd", "compute_revenue_per_tick"), ("cash", "cash_change_per_tick")):
                a1, a0 = d1.get(key), old[1].get(key)
                if isinstance(a1, (int, float)) and isinstance(a0, (int, float)):
                    money[name] = round((a1 - a0) / dt, 2)
            money["window_ticks"] = dt
    except Exception:
        pass
    out["money"] = money
    try:
        tick = out["tick"] or 0
        recs = state.receipts(max(0, tick - 150), limit=200) or []
        rel = [r for r in recs if node in str(r.get("summary", "")) or any(i in str(r.get("summary", "")) for i in ids)]
        out["recent_receipts"] = [{k: r.get(k) for k in ("tick", "ok", "summary")} for r in rel[-8:]]
    except Exception:
        pass
    if signals is not None:
        try:
            sig = signals.recent(limit=40)
            out["signals"] = [s for s in sig if s.get("subject") in ids or node in str(s.get("subject"))][:8]
        except Exception:
            pass
    return out


def site_tools(state, launch_planner=None, signals=None) -> list:
    from .tools import ToolSpec, _schema, _wrap

    def handler(a: dict):
        node = a.get("node")
        if not node:
            return {"error": "give node (an orbit node id like 'leo_return' or a spaceport like 'earth_wallops')"}
        return site_report(state, str(node), launch_planner, signals)
    return [ToolSpec("site_report", "Situation report for one site (orbit node or spaceport): weather, every asset's "
                     "health/temperature/fuel/power, kits on the ground, money (cash, revenue and cash change per tick), "
                     "hazards, recent receipts and signals there.",
                     _schema({"node": {"type": "string"}}, ["node"]), _wrap(handler))]
