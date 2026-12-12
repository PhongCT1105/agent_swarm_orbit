"""The organization: departments, their skills, the actions each one owns, and budgets.

Topology (hub-and-spoke + blackboard):

                       ┌──────────────── CEO / Capital Committee ───────────────┐
                       │ approves capex proposals, sets department budgets,     │
                       │ writes strategy memos                                  │
                       └───────▲──────────────────────────────▲─────────────────┘
                     proposals │                              │ proposals
   ┌────────────┬────────────┬─┴──────────┬────────────┬──────┴─────┬────────────┐
   │ Market     │ Engineering│ Launch &   │ Fleet Ops  │ Treasury & │ Business   │ Exploration
   │ Intel      │ & Design   │ Logistics  │ (FDIR)     │ Trading    │ Development│ & Research
   └────────────┴────────────┴────────────┴────────────┴────────────┴────────────┘
          ▲ all departments read/write the memo board (blackboard) and lessons ▲
   Risk & Audit is code, not an LLM: the policy gate prices and checks every batch.

Every action kind has an owner department; a department can only propose or run
actions it owns. Capex goes through the CEO; routine actions (petty cash) run
directly through the gate.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List

TOTAL_LLM_CAP_USD = 150.0


@dataclass(frozen=True)
class Department:
    key: str
    name: str
    mission: str
    skills: str                      # domain knowledge injected into its system prompt
    owned_actions: frozenset
    read_tools: tuple
    effort: str = "medium"
    cadence_ticks: int = 40          # how often it convenes (triggers can wake it earlier)
    petty_cash_per_cycle: float = 0.0   # routine spend allowed without CEO approval
    llm_cap_usd: float = 10.0
    initial_budget: float = 0.0      # capex envelope before the CEO reallocates
    wake_on_alert: bool = False
    scope_assets: frozenset = frozenset()   # non-empty = may only act on these assembly ids (field supervisors)


MARKET = Department(
    key="market", name="Market Intelligence",
    mission="Watch prices, demand saturation, RFPs, service listings, comms and rival standings; tell the other "
            "departments where money can be made and where it cannot.",
    skills="Elastic demand P(Q)=P_base/(1+0.65*Q/Q_cap). Compare marginal revenue at the supply your next project "
           "adds. Leaderboard shows rivals' NEV and off-Earth value; infer their strategies. Flag saturated sectors "
           "(saturation_ratio>1) and open niches. You own no spending actions: you write memos.",
    owned_actions=frozenset(),
    read_tools=("market_playbooks", "estimate_beamed_revenue", "project_economics", "milestone_status", "get_forecast", "forecast_accuracy", "get_signals", "get_state", "get_market", "get_leaderboard", "get_rfps", "get_listings", "get_comms",
                "get_contracts", "get_catalog", "economics", "match_phase"),
    effort="low", cadence_ticks=20, llm_cap_usd=12.0,
)

ENGINEERING = Department(
    key="engineering", name="Engineering & Design",
    mission="Design blueprints and vehicles, write and validate flight software and site-autonomy (FDIR) programs "
            "that keep assets alive and earning.",
    skills="NEXT-STAGE DESIGN RULES (measured): a kit with no engine can never leave the node it is deployed at; "
           "to serve meo_ring/geo_ring either fly the kit there on the launcher's orbital leg (needs enough propellant: "
           "server rule prop = (dry_remaining + payload) * (exp(dv/(Isp*9.80665)) - 1); leo_return->meo_ring costs "
           "~5092 m/s) or design a propulsive satellite/tug (SunSat + hydrolox kick stage, e.g. dry ~10 t + 27 t prop). "
           "Cheap public milestones: booster recovery (bind booster_landing flight software, qualify phase "
           "'booster_landing' on the stand, reusable first stage) and safe return (reentry capsule + "
           "atmospheric_reentry software, already stand-qualified as zg-reentry). "
           "Thermal: runaway >395 K costs -28% health/tick; nominal bus 238-345 K; radiators reject 180 kW each; "
           "solar_power_transmitter generates 68 kW heat. Vacuum-only blueprints (large solar/radiator, shipyard, "
           "nuclear/electric) cannot launch from Earth. Site autonomy step_site(telem, mem) must be Python-subset "
           "(no classes/lambdas/try/comprehensions; only `import math`) and <=24,576 bytes; check with "
           "validate_program before uploading. Read the flight-vm and physics docs when unsure.",
    owned_actions=frozenset({"register_blueprint", "design_parametric_vehicle", "upload_flight_software",
                             "bind_flight_software", "upload_site_autonomy", "delete_site_autonomy",
                             "delete_blueprint", "delete_flight_software"}),
    read_tools=("nemo_flight_programs", "payload_envelope", "nemo_ground_history", "thermal_power_check", "preflight_checklist", "project_economics", "get_signals", "get_state", "get_catalog", "get_asset_history", "get_events", "get_receipts", "read_docs",
                "get_action_schema", "validate_program", "economics"),
    effort="high", cadence_ticks=40, llm_cap_usd=22.0,
)

LAUNCH = Department(
    key="launch", name="Launch & Logistics",
    mission="Turn approved designs into hardware in the right orbit: build or pack kits, buy propellant, refuel, "
            "launch on clear weather, deploy kits, move cargo and fuel.",
    skills="STAGING RULE (server): launch_transit from the surface must target a LOW parking orbit (e.g. "
           "leo_return); higher nodes are reached by a second launch_transit from orbit with tof_hours from "
           "plan_transfer (a Lambert leg; check propellant first). Do not deploy an engineless kit short of its "
           "destination unless you intend it to stay there. "
           "Earth launches need launch_azimuth_deg inside the spaceport corridor (use solve_azimuth); orbital legs "
           "need tof_hours (use plan_transfer). build_assembly packed=true makes a PayloadKit; launch_transit takes "
           "kits=[...]; deploy_kit unpacks at the current node. Propellant split by stage type (methalox LOX 78%, "
           "hydrolox LOX 85.7%). Max 500 t per spot_trade. Weather scrubs happen; hold, do not override. Start every launch with plan_launch: it "
           "returns a checked, ordered batch (fuel buys, refuel, launch_transit with azimuth) plus deploy followups and "
           "lists problems to fix first; check launch_window for weather. Proven "
           "reference (an earlier company): a Heavy-A carried 3 SunSat-1 kits (~23.4 t) to LEO. Our home spaceport is in "
           "the digest; high-latitude pads reach polar/SSO orbits cheaply and equatorial ones expensively. HTTP 200 only means queued; "
           "wait for the receipt.",
    owned_actions=frozenset({"build_assembly", "refuel_assembly", "launch_transit", "deploy_kit", "transfer_cargo",
                             "transfer_propellant", "earth_surface_transfer", "dock_assemblies",
                             "undock_assembly", "spot_trade"}),
    read_tools=("nemo_flight_programs", "payload_envelope", "repair_plan", "pending_handoffs", "site_report", "preflight_checklist", "thermal_power_check", "project_economics", "milestone_status", "plan_launch", "launch_window", "launch_history", "get_state", "get_catalog", "get_receipts",
                "get_events", "solve_azimuth", "plan_transfer", "get_action_schema", "get_market", "get_safety_status"),
    effort="medium", cadence_ticks=40, llm_cap_usd=18.0,
)

OPS = Department(
    key="ops", name="Fleet Operations (FDIR)",
    mission="Keep every asset in space alive and earning: watch health and bus temperature, throttle duty cycles, "
            "repair, bind site autonomy, scrap or repack dying hardware before it becomes debris.",
    skills="Health below 5% = wreck valued at 0.05x and debris. Throttle (set_policy duty_cycle) before bus passes "
           "345 K. Off-Earth repair needs a co-located Fabricator/ShipyardCore/FrameMobile plus structural_parts "
           "(and avionics); repack needs health >= 50%. Every off-Earth assembly must have site autonomy bound. "
           "Commands off-Earth are store-and-forward; check receipts. You may run routine actions directly "
           "(petty cash) instead of proposing them.",
    owned_actions=frozenset({"set_policy", "repair_assembly", "scrap_assembly", "repack_assembly",
                             "bind_site_autonomy", "cancel_queued_command", "transfer_power"}),
    read_tools=("pending_handoffs", "repair_plan", "site_report", "thermal_power_check", "nev_breakdown", "get_forecast", "get_signals", "get_safety_status", "get_state", "get_asset_history", "get_events", "get_receipts",
                "get_catalog", "economics"),
    effort="medium", cadence_ticks=20, petty_cash_per_cycle=50_000.0, llm_cap_usd=25.0, wake_on_alert=True,
)

TREASURY = Department(
    key="treasury", name="Treasury & Trading",
    mission="Manage cash and the balance sheet: sell surplus inventory, buy inputs cheaply with limit orders, repay "
            "debt, keep the reserve, and report each department's return on capital to the CEO.",
    skills="NEV = cash + escrow + 1.10x active off-Earth infra (wrecks 0.05x) + fleets/kits/boosters/pads + "
           "conservative stockpiles - debt. Credit costs 2% + 0.015%/tick and is blocked by policy. Spot bid/ask "
           "spread 14%; P2P limit orders clear in uniform-price batches with a 50 bps fee. Inventory liquidates at "
           "0.85 on Earth, 0.08 on surfaces.",
    owned_actions=frozenset({"post_market_order", "cancel_market_order", "repay_credit", "spot_trade",
                             "draw_credit"}),  # draw_credit stays blocked by the policy gate
    read_tools=("nemo_ground_history", "revenue_opportunities", "market_playbooks", "nev_breakdown", "financing_options", "project_economics", "get_track_record", "budget_advice", "department_scorecard", "match_phase", "get_forecast", "get_safety_status", "get_state", "get_market",
                "get_leaderboard", "get_receipts", "economics"),
    effort="low", cadence_ticks=40, petty_cash_per_cycle=20_000.0, llm_cap_usd=10.0,
)

BIZDEV = Department(
    key="bizdev", name="Business Development",
    mission="First call revenue_opportunities: publish utility tariffs on every asset rivals can pay for (our shipyard first, priced just under rival tariffs), keep sell orders for true surplus, bid open RFPs. " 
            "Earn money from other companies: bid on RFPs, sell services (launch rideshare, pad access, power, "
            "haulage, software licences), negotiate P2P contracts and consortia, set tariffs.",
    skills="RFP bids are sealed reverse auctions (35-100% of ceiling) with a 10% performance bond; defaulting "
           "costs. Our home pad (see digest) can be opened to other teams with set_earth_pad_tariff. Service listings: haulage, "
           "power_supply, refining, survey_intel, commodity_supply, launch_rideshare, depot_fuel, software_license. "
           "Only promise what Launch/Ops can deliver; coordinate via memos.",
    owned_actions=frozenset({"publish_service_listing", "cancel_listing", "propose_p2p_contract",
                             "accept_p2p_contract", "cancel_p2p_proposal", "submit_rfp_bid", "propose_consortium",
                             "claim_consortium_leg", "set_utility_tariff", "set_earth_pad_tariff", "build_earth_pad",
                             "send_comms", "set_trusted_peers", "set_peering_policy", "subscribe_power_grid",
                             "buy_depot_fuel", "commission_shipyard_build"}),
    read_tools=("revenue_opportunities", "market_playbooks", "read_inbox", "deal_opportunities", "project_economics", "get_forecast", "get_signals", "get_state", "get_rfps", "get_listings", "get_contracts", "get_comms", "get_market",
                "get_leaderboard", "economics", "launch_history"),
    effort="medium", cadence_ticks=40, llm_cap_usd=15.0,
)

EXPLORATION = Department(
    key="exploration", name="Exploration & Research",
    mission="Find the next profitable frontier and cut uncertainty cheaply: test stands before big launches, "
            "surface prospecting scans, measuring wear rates at untested nodes.",
    skills="Autonomy test stand costs $750, flight test stand $2,000; the shared test budget is in the digest (SPENDING LIMITS). A test that saves a "
           "$265k failed launch is worth it. scan_surface_swathe maps ore grades for mining plans. Prefer "
           "questions whose answer changes a capex decision.",
    owned_actions=frozenset({"scan_surface_swathe", "fire_mass_driver"}),
    read_tools=("payload_envelope", "market_playbooks", "milestone_status", "get_signals", "launch_history", "get_state", "get_catalog", "get_asset_history", "read_docs", "economics",
                "plan_transfer", "match_phase"),
    effort="medium", cadence_ticks=60, llm_cap_usd=13.0,
)

REVIEW = Department(
    key="review", name="Strategy Review (Chief of Staff)",
    mission="Keep the company's strategy current from its own evidence. Every run: call market_playbooks first; "
            "if the market moved (a sector CROWDING or SATURATED, another UNSUPPLIED) or the MARKET SIGNAL line ranks a "
            "different playbook first, adopt the right one with set_active_playbook (combine with '+') and re-aim the "
            "standing priorities at it. Then call ops_review, read the worst "
            "findings (fast or accelerating wear, scarce repair inputs, controllers fighting over one asset, recurring "
            "failed actions, idle hardware, falling income, scale-up economics), then (1) rewrite the STANDING "
            "PRIORITIES with set_standing_priorities: 3-6 short imperative lines, most valuable first, each naming the "
            "owner department and a measurable target; (2) post ONE memo to the CEO with the single decision you want "
            "this cycle (with numbers), and memos to the owning departments for anything operational; (3) record a "
            "lesson when a pattern repeats. Do not repeat priorities that are done; drop them. Then finish.",
    skills="Score = cash + escrow + 0.8 x fleet cost x health + 0.88 x off-Earth infra cost x health + pads + inventory "
           "- debt. Buying hardware always lowers the score at once (fuel and expended stages count $0); only revenue "
           "and local fabrication raise it. The leader (~$48M) is ~$41M cash from operations and only ~$7M hardware. "
           "Beamed power: a healthy SunSat at LEO earns ~$460/tick (1.47 MWh x ~$314/MWh), output scales with health; "
           "extra satellites barely move the price (ten more cut it ~4.5%), so each one launched in the next hour is "
           "worth ~$2-2.8M gross by match end if kept healthy. Wear rises steeply with bus temperature: above ~315 K "
           "it runs 4-10x the base rate, so heat control (duty_cycle, radiators) is worth more than a repair. Repairs "
           "(+25% each) need a co-located fabricator plus ~0.8 t structural_parts + 0.15 t avionics + 15 kWh; "
           "fabricate_parts turns 1.4 t metals + 0.3 t silicon into 1.25 t parts; step_site auto_repair/repair_kw "
           "automate repairs on site. Zero-g manufacturing (shipyard_core recipes, e.g. zero_g_biopharma ~6.8x input "
           "value) has no supplier yet but is unproven: test one small batch before committing. Inter-team market is "
           "thin (5 of 74 teams ever completed a contract); do not count on selling services.",
    owned_actions=frozenset(),
    read_tools=("revenue_opportunities", "market_playbooks", "set_active_playbook", "ops_review", "set_standing_priorities", "get_standing_priorities", "repair_plan", "site_report",
                "pending_handoffs", "estimate_beamed_revenue", "project_economics", "nev_breakdown",
                "milestone_status", "get_signals", "get_receipts", "match_phase", "get_track_record"),
    effort="medium", cadence_ticks=50, llm_cap_usd=12.0,
)

DEPARTMENTS: List[Department] = [MARKET, ENGINEERING, LAUNCH, OPS, TREASURY, BIZDEV, EXPLORATION, REVIEW]
BY_KEY: Dict[str, Department] = {d.key: d for d in DEPARTMENTS}

CEO_LLM_CAP_USD = TOTAL_LLM_CAP_USD - sum(d.llm_cap_usd for d in DEPARTMENTS)   # 35.0
CEO_READ_TOOLS = ("nemo_flight_programs", "payload_envelope", "nemo_ground_history", "revenue_opportunities", "market_playbooks", "set_active_playbook", "get_standing_priorities", "set_standing_priorities", "ops_review", "pending_handoffs", "repair_plan", "read_inbox", "site_report", "preflight_checklist", "nev_breakdown", "project_economics", "financing_options", "milestone_status", "get_track_record", "get_outcome", "get_forecast", "budget_advice", "department_scorecard", "match_phase", "get_safety_status", "get_signals",
                  "get_state", "get_market", "get_leaderboard", "get_asset_history", "economics", "get_receipts",
                  "launch_history")


def action_owners() -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for d in DEPARTMENTS:
        for k in d.owned_actions:
            out.setdefault(k, []).append(d.key)
    return out


def cadence_mult() -> float:
    """$SWARM_CADENCE_MULT stretches every cadence (2 = convene half as often) to save LLM spend.
    Alerts still wake the departments that wake on alerts."""
    try:
        return max(1.0, float(os.environ.get("SWARM_CADENCE_MULT", "1")))
    except ValueError:
        return 1.0


def due_departments(tick: int, last_run: Dict[str, int], alert: bool) -> List[str]:
    """Departments whose cadence has elapsed (or that wake on alerts)."""
    due = []
    mult = cadence_mult()
    for d in DEPARTMENTS:
        last = last_run.get(d.key)
        if last is None or tick - last >= d.cadence_ticks * mult or (alert and d.wake_on_alert):
            due.append(d.key)
    return due
