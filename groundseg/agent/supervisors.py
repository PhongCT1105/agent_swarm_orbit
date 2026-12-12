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

SUP_READ_TOOLS = ("get_asset_history", "thermal_power_check", "get_events", "get_signals", "get_receipts",
                  "get_forecast", "get_action_schema")
SUP_CADENCE_TICKS = 20
SUP_LLM_CAP_USD = 4.0

_SKILLS = ("Thermal: runaway above 395 K costs -28% health per tick; keep the bus inside 238-345 K by lowering "
           "set_policy duty_cycle (0.0-1.0) before 345 K and restoring it once cool. Health <= 5% is a wreck worth "
           "~0. Wear erodes NEV every tick (value ~ health). Off-Earth repair needs a co-located Fabricator, "
           "ShipyardCore or FrameMobile; if health trends toward 50% with no repair asset at your node, say so "
           "early in your report so Engineering/Launch can send one. Commands to assets out of ground contact are "
           "queued by the server: do not resend them.")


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
                 "anomalies early. " + _report_rule("node")),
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
                 "on arrival (deploy, next leg, refuel). " + _report_rule("flight")),
        skills=_SKILLS, owned_actions=frozenset({"set_policy"}), read_tools=SUP_READ_TOOLS, effort="low",
        cadence_ticks=10, petty_cash_per_cycle=1.0, llm_cap_usd=SUP_LLM_CAP_USD, wake_on_alert=True,
        scope_assets=frozenset({aid}))


def build_supervisors(assets: Iterable[dict], home_prefix: str = "earth") -> Dict[str, Department]:
    """Supervisors for the live fleet: one per off-Earth node with healthy-or-salvageable hardware, one per
    vehicle in transit. Earth-side assets are left to the departments."""
    by_node: Dict[str, List[dict]] = {}
    sups: Dict[str, Department] = {}
    for a in assets:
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
    return sups
