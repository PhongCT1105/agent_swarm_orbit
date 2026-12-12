"""Finance & economy: NEV decomposition, project economics, beamed-energy revenue and credit financing.

Every rule below is either from the official docs (data/docs/skill.md, /v1/market/macro) or fitted from
data we recorded (data/groundseg.sqlite3, co-36931; data/spacey.sqlite3, co-38349):

* NEV = cash + escrowed_cash + fleet_value + infrastructure_value + earth_pads_and_boosters_value
  + inventory_value - credit_debt.  Our own leaderboard row satisfies this with zero residual at every one
  of 515 recorded ticks.
* Appraisal (fitted, exact to the cent): fleet (any blueprint with propulsion) = 0.8 x cost_basis x health;
  infrastructure (no propulsion) = 0.8 x 1.10 x cost_basis x health off Earth, 0.8 x cost_basis on Earth;
  payload kits = 0.8 x cost_basis; wrecks (health <= 5%) x 0.05.  0.8 is the catalog
  ``salvage_value_factor``.  So $1 of Earth-built hardware is worth $0.80 of NEV the moment it is bought and
  $0.88 once deployed off Earth, then decays with health.  Launch propellant and expended vehicles are sunk.
  The home pad is not appraised (idle companies sit at $4,000,000 + 0.8 x $199,089 = $4,159,271).
* Elastic demand P(Q) = P_base / (1 + 0.65 Q / Q_cap(t)), Q_cap(t) = Q_cap0 (1 + g t / 10080) with
  g = 0.40 beamed energy, 0.42 compute, 2.6 zero-g, 2.2 rare metals (matches /v1/market/macro exactly).
* Beamed energy per solar_power_transmitter (420 kW) at health 1, measured: LEO 1.47 MWh/tick,
  sso_polar 1.61, meo_ring 2.71; output scales linearly with health.  GEO is unmeasured: coupling 1.00 x the
  MEO-measured sunlit duty.
* Credit: 2% origination fee + 0.00015/tick interest; $1M ceiling, $2.5M after first Earth orbit.
  draw_credit is blocked by the policy gate; nothing here ever draws.
"""
from __future__ import annotations

import math
from typing import Any, Optional

from .digest import MATCH_END_TICK, asset_metrics
from .tools import ToolSpec, _schema, _wrap

TICK_HOURS = 8.64
SALVAGE_VALUE_FACTOR = 0.8
OFF_EARTH_ACTIVE_MULT = 1.10
WRECK_HEALTH = 0.05
WRECK_MULT = 0.05
CREDIT_FEE = 0.02
CREDIT_INTEREST_PER_TICK = 0.00015
CREDIT_LINE_BASE = 1_000_000.0
CREDIT_LINE_AFTER_ORBIT = 2_500_000.0
CREDIT_SAFETY_MULTIPLE = 2.0      # project gain net of credit cost must be >= 2x the credit cost
DEFAULT_RESERVE_FLOOR = 500_000.0
SATURATION_SLOPE = 0.65
CLEARING_FEE_BPS = 50.0
SPT_GEN_KW = 420.0                # solar_power_transmitter power_gen_kw (catalog)

NEV_COMPONENTS = ("cash", "escrowed_cash", "fleet_value", "infrastructure_value", "earth_pads_and_boosters_value",
                  "inventory_value")
NEV_FORMULA = ("NEV = cash + escrowed_cash + fleet_value + infrastructure_value + earth_pads_and_boosters_value "
               "+ inventory_value - credit_debt")
PROPULSION_FLAGS = ("has_high_thrust", "has_booster_stage", "has_ion_drive", "has_ntp_drive")

SECTORS: dict[str, dict] = {
    "beamed_energy": {"base_price": 480.0, "q_cap0": 115.0, "growth": 0.40, "unit": "MWh"},
    "orbital_compute": {"base_price": 620.0, "q_cap0": 90.0, "growth": 0.42, "unit": "PFLOP-tick"},
    "zero_g_manufacturing": {"base_price": 175_000.0, "q_cap0": 62.0, "growth": 2.6, "unit": "tonne"},
    "rare_metals": {"base_price": 105_000.0, "q_cap0": 135.0, "growth": 2.2, "unit": "tonne"},
}

LEO_NODES = frozenset({"leo_equatorial", "leo_return", "leo_freeflyer"})
BEAM_COUPLING = {"geo_ring": 1.00, "meo_ring": 0.88, "sso_polar": 0.88, **{n: 0.62 for n in LEO_NODES}}
# measured MWh/tick per 420 kW transmitter at health 1.0 (co-36931, ticks 1100-3000)
MEASURED_MWH_PER_SPT = {"leo": 1.47, "sso_polar": 1.61, "meo_ring": 2.71}
GEO_DUTY_PROXY = MEASURED_MWH_PER_SPT["meo_ring"] / (SPT_GEN_KW * TICK_HOURS / 1000.0 * BEAM_COUPLING["meo_ring"])


# ----------------------------------------------------------------------------- small helpers
def _f(x: Any, default: Optional[float] = None) -> Optional[float]:
    if x is None or isinstance(x, bool):
        return default
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _r(x: Optional[float], nd: int = 2) -> Optional[float]:
    return None if x is None else round(float(x), nd)


def _on_earth(node: Any) -> bool:
    n = str(node or "")
    return n == "earth" or n.startswith("earth_")


def _is_fleet(bp: Optional[dict]) -> Optional[bool]:
    if not isinstance(bp, dict):
        return None
    return any(bool(bp.get(k)) for k in PROPULSION_FLAGS) or (_f(bp.get("thrust_kn"), 0.0) or 0.0) > 0


# ----------------------------------------------------------------------------- appraisal / NEV
def nev_from_components(score: dict) -> float:
    return sum(_f(score.get(k), 0.0) for k in NEV_COMPONENTS) - _f(score.get("credit_debt"), 0.0)


def appraise_asset(cost_basis: float, health: float, *, fleet: bool, off_earth: bool,
                   salvage: float = SALVAGE_VALUE_FACTOR) -> float:
    """Server appraisal of one live assembly (fitted to the cent on recorded leaderboard rows)."""
    h = max(0.0, min(1.0, float(health)))
    v = float(cost_basis) * h * salvage
    if h <= WRECK_HEALTH:
        v *= WRECK_MULT                 # a wreck is not "active": 0.05x replaces the 1.10x
    elif not fleet and off_earth:
        v *= OFF_EARTH_ACTIVE_MULT
    return v


def appraise_kit(cost_basis: float, salvage: float = SALVAGE_VALUE_FACTOR) -> float:
    return float(cost_basis) * salvage


def model_asset_values(snapshot: dict) -> dict:
    """Recompute fleet_value and infrastructure_value from a compact snapshot's assemblies and kits."""
    bps = snapshot.get("blueprints") or {}
    assets, fleet_v, infra_v = [], 0.0, 0.0
    for aid, a in (snapshot.get("assemblies") or {}).items():
        if not isinstance(a, dict):
            continue
        cb, h = _f(a.get("cost_basis")), _f(a.get("health"))
        if cb is None or h is None:
            continue
        cls = _is_fleet(bps.get(str(a.get("blueprint_id"))))
        fleet = True if cls is None else cls   # unknown blueprint: the lower (fleet) appraisal
        off = not _on_earth(a.get("node_id"))
        v = appraise_asset(cb, h, fleet=fleet, off_earth=off)
        if fleet:
            fleet_v += v
        else:
            infra_v += v
        assets.append({"id": aid, "label": a.get("label"), "node_id": a.get("node_id"), "class":
                       "fleet" if fleet else "infrastructure", "cost_basis": _r(cb), "health": _r(h, 4),
                       "appraised": _r(v), "factor": _r(v / cb if cb else 0.0, 4),
                       "blueprint_known": cls is not None, "_fleet": fleet, "_off": off, "_cb": cb})
    kits = []
    for kid, k in (snapshot.get("payload_kits") or {}).items():
        cb = _f((k or {}).get("cost_basis"))
        if cb is None:
            continue
        v = appraise_kit(cb)
        infra_v += v
        kits.append({"id": kid, "label": k.get("label"), "node_id": k.get("node_id"), "cost_basis": _r(cb),
                     "appraised": _r(v)})
    return {"fleet_value": fleet_v, "infrastructure_value": infra_v, "assets": assets, "kits": kits}


def _company_id(snap: dict) -> Optional[str]:
    return snap.get("company_id") or (snap.get("score") or {}).get("company_id")


def _our_row(leaderboard: Optional[dict], cid: Optional[str]) -> tuple[Optional[dict], Optional[int]]:
    for row in (leaderboard or {}).get("leaderboard") or []:
        sc = (row or {}).get("score") or {}
        if cid and sc.get("company_id") == cid:
            return sc, row.get("rank")
    return None, None


def nev_breakdown(state) -> dict:
    """Our NEV decomposed per the server formula, the residual against the reported NEV, and a model
    re-appraisal of every assembly and kit from the cached compact snapshot (never forces a metered pull)."""
    snap = _safe(state.cached_snapshot) or {}
    lb = _safe(lambda: state.market("leaderboard"))
    cid = _company_id(snap)
    row, rank = _our_row(lb, cid)
    snap_score = snap.get("score") or {}
    snap_tick, lb_tick = snap.get("tick"), (lb or {}).get("tick")
    use_lb = row is not None and (not snap_score or (lb_tick is not None and (snap_tick is None or lb_tick >= snap_tick)))
    if use_lb:
        reported, source = row, f"leaderboard@{lb_tick}"
    elif snap_score:
        reported, source = snap_score, f"snapshot@{snap_tick}"
    else:
        return {"error": "no NEV data yet: no compact snapshot score and no leaderboard row for us",
                "formula": NEV_FORMULA}
    keys = NEV_COMPONENTS + ("credit_debt", "net_economic_value", "physical_off_earth_assets_value",
                             "depot_inventory_value", "asset_salvage_value", "penalties")
    rep = {k: _r(_f(reported.get(k))) for k in keys}
    recomputed = nev_from_components(reported)
    nev_rep = _f(reported.get("net_economic_value"))
    out: dict = {"tick": _safe(state.tick), "source": source, "rank": rank, "formula": NEV_FORMULA,
                 "reported": rep, "recomputed_nev": _r(recomputed),
                 "residual_vs_reported": _r(None if nev_rep is None else nev_rep - recomputed, 4)}

    model = model_asset_values(snap) if snap else {"fleet_value": 0.0, "infrastructure_value": 0.0,
                                                   "assets": [], "kits": []}
    decay = 0.0
    for a in model["assets"]:
        series = _safe(lambda: state.asset_series(a["id"], 200)) or []
        wear = asset_metrics(series).get("wear_per_tick") if series else None
        a["wear_per_tick"] = wear
        if wear:
            mult = SALVAGE_VALUE_FACTOR * (1.0 if a["_fleet"] or not a["_off"] else OFF_EARTH_ACTIVE_MULT)
            decay += a["_cb"] * mult * wear
    for a in model["assets"]:
        for k in ("_fleet", "_off", "_cb"):
            a.pop(k, None)
    out["model"] = {
        "as_of_snapshot_tick": snap_tick,
        "fleet_value": _r(model["fleet_value"]), "infrastructure_value": _r(model["infrastructure_value"]),
        "residual_fleet": _r(model["fleet_value"] - _f(snap_score.get("fleet_value"), 0.0), 4) if snap_score else None,
        "residual_infrastructure": _r(model["infrastructure_value"] - _f(snap_score.get("infrastructure_value"), 0.0), 4)
        if snap_score else None,
        "appraisal_decay_per_tick": _r(decay, 2),
        "assets": sorted(model["assets"], key=lambda a: -(a["appraised"] or 0))[:25],
        "kits": model["kits"][:25],
    }
    cash, debt = _f(reported.get("cash"), 0.0), _f(reported.get("credit_debt"), 0.0)
    kits_v = sum(k["appraised"] or 0 for k in model["kits"])
    earth_infra = sum(a["appraised"] or 0 for a in model["assets"]
                      if a["class"] == "infrastructure" and _on_earth(a["node_id"]))
    levers = [
        "Every $1 spent on Earth-built hardware is $0.80 of NEV at once (salvage factor 0.8): a build costs 20% "
        "of its price in NEV until it earns that back.",
        "Infrastructure (no propulsion) deployed off Earth is appraised 0.88x cost x health (1.10 x 0.8); craft "
        "with any thruster stay at 0.8x even in orbit.",
        "Propellant and expended launch vehicles are sunk: their NEV is gone when they burn.",
        "Appraisal is proportional to health: wear erodes NEV every tick and a wreck (<=5% health) is worth ~0.",
    ]
    if kits_v + earth_infra > 0:
        levers.append(f"${kits_v + earth_infra:,.0f} of appraised kits/infrastructure sits on Earth at 0.8x: "
                      f"deploying it off Earth adds 10% (${0.1 * (kits_v + earth_infra):,.0f}) before revenue.")
    if decay > 0:
        left = max(0, MATCH_END_TICK - int(out["tick"] or snap_tick or 0))
        levers.append(f"Measured wear erodes ${decay:,.0f}/tick of appraisal (~${decay * left:,.0f} by match end "
                      f"if unrepaired); repairs that cost less than that are NEV-positive.")
    if debt > 0:
        left = max(0, MATCH_END_TICK - int(out["tick"] or 0))
        levers.append(f"Debt ${debt:,.0f} costs ${debt * CREDIT_INTEREST_PER_TICK:,.0f}/tick "
                      f"(~${debt * ((1 + CREDIT_INTEREST_PER_TICK) ** left - 1):,.0f} by match end): repay from "
                      f"cash above the reserve floor.")
    if cash and nev_rep:
        levers.append(f"Cash is {cash / nev_rep:.0%} of NEV.")
    out["levers"] = levers
    return out


# ----------------------------------------------------------------------------- markets
def q_cap(sector: str, tick: float) -> float:
    s = SECTORS[sector]
    return s["q_cap0"] * (1.0 + s["growth"] * max(0.0, float(tick)) / MATCH_END_TICK)


def saturation_price(base_price: float, supply_over_cap: float) -> float:
    return float(base_price) / (1.0 + SATURATION_SLOPE * max(0.0, float(supply_over_cap)))


def sector_price(sector: str, world_supply: float, tick: Optional[float] = None,
                 capacity: Optional[float] = None, base_price: Optional[float] = None) -> float:
    cap = capacity if capacity else q_cap(sector, tick or 0)
    base = base_price if base_price else SECTORS[sector]["base_price"]
    return saturation_price(base, world_supply / cap if cap > 0 else 0.0)


def sector_from_macro(macro: Optional[dict], sector: str) -> Optional[dict]:
    if not isinstance(macro, dict):
        return None
    s = (macro.get("sectors") or (macro.get("macro_economy") or {}).get("sectors") or {}).get(sector)
    return s if isinstance(s, dict) else None


def transmitter_kw(blueprint: Optional[dict]) -> float:
    if not isinstance(blueprint, dict):
        return 0.0
    mods = blueprint.get("modules") or []
    return SPT_GEN_KW * sum(1 for m in mods if (m.get("kind") if isinstance(m, dict) else m) == "solar_power_transmitter")


def beamed_mwh_per_tick(gen_kw: float, node_id: str, health: float = 1.0) -> dict:
    """MWh/tick sold into ``beamed_energy`` by ``gen_kw`` of solar_power_transmitter capacity at ``node_id``."""
    node = str(node_id or "")
    h = max(0.0, min(1.0, float(health)))
    if node in LEO_NODES:
        key = "leo"
    elif node in MEASURED_MWH_PER_SPT:
        key = node
    else:
        key = None
    if key is not None:
        per_kw = MEASURED_MWH_PER_SPT[key] / SPT_GEN_KW
        return {"mwh_per_tick": float(gen_kw) * per_kw * h, "basis": "measured", "coupling": BEAM_COUPLING[node],
                "note": f"measured {MEASURED_MWH_PER_SPT[key]} MWh/tick per 420 kW transmitter at health 1 "
                        f"({key}), linear in health"}
    if node == "geo_ring":
        return {"mwh_per_tick": float(gen_kw) * TICK_HOURS / 1000.0 * BEAM_COUPLING[node] * GEO_DUTY_PROXY * h,
                "basis": "theory", "coupling": 1.0,
                "note": f"GEO unmeasured: coupling 1.00 x sunlit duty {GEO_DUTY_PROXY:.3f} (MEO-measured proxy)"}
    return {"mwh_per_tick": 0.0, "basis": "none", "coupling": 0.0,
            "note": f"{node or '?'} is not an Earth orbital shell: no beamed-energy revenue"}


def estimate_beamed_revenue(gen_kw: float, node_id: str, sector: Optional[dict], tick: float, count: int = 1,
                            health: float = 1.0, our_supply_mwh: float = 0.0) -> dict:
    """Revenue of adding ``count`` transmitters' output to the beamed-energy market, including the price
    drop it causes on the whole market and on our existing output (cannibalisation)."""
    per = beamed_mwh_per_tick(gen_kw, node_id, health)
    added = per["mwh_per_tick"] * max(0, int(count))
    s = sector or {}
    base = _f(s.get("base_price_usd"), SECTORS["beamed_energy"]["base_price"])
    cap = _f(s.get("demand_capacity")) or q_cap("beamed_energy", tick)
    world = _f(s.get("tick_world_supply"), 0.0)
    ours = max(0.0, min(float(our_supply_mwh or 0.0), world)) if world else max(0.0, float(our_supply_mwh or 0.0))
    p_now = _f(s.get("clearing_price_usd")) or saturation_price(base, world / cap)
    p_after = saturation_price(base, (world + added) / cap)
    cap_end = q_cap("beamed_energy", MATCH_END_TICK) * (cap / q_cap("beamed_energy", tick) if tick else 1.0)
    p_end = saturation_price(base, (world + added) / cap_end)
    gross = added * p_after
    marginal = (ours + added) * p_after - ours * p_now
    return {"node_id": node_id, "count": count, "gen_kw_each": gen_kw, "health": health,
            "added_mwh_per_tick": added, "basis": per["basis"], "basis_note": per["note"],
            "world_supply_mwh": world, "our_supply_mwh": ours, "demand_capacity": cap,
            "price_now": p_now, "price_after": p_after, "price_at_match_end_same_supply": p_end,
            "gross_revenue_per_tick": gross, "marginal_revenue_per_tick": marginal,
            "cannibalisation_per_tick": gross - marginal,
            "assumptions": "rival supply held at today's level; demand capacity grows linearly to match end; "
                           "revenue = MWh x uniform clearing price"}


# ----------------------------------------------------------------------------- project economics
def project_economics(capex: float, revenue_per_tick: float, opex_per_tick: float = 0.0,
                      lifetime_ticks: Optional[int] = None, start_tick: int = 0, *, deploy_ticks: int = 0,
                      launch_cost: float = 0.0, wear_per_tick: float = 0.0, start_health: float = 1.0,
                      off_earth: bool = True, infrastructure: bool = True, revenue_scales_with_health: bool = True,
                      end_tick: int = MATCH_END_TICK) -> dict:
    """Cash payback and NEV impact of one project, to match end.

    ``capex`` is the appraised hardware cost (its cost_basis); ``launch_cost`` is what is burned getting it
    there (propellant, expended vehicle) and is never appraised.  Revenue is ``revenue_per_tick`` at
    ``start_health`` and, when ``revenue_scales_with_health`` (true for beamed energy), falls with health.
    """
    capex, rev, opex = float(capex), float(revenue_per_tick), float(opex_per_tick or 0.0)
    launch, wear = float(launch_cost or 0.0), max(0.0, float(wear_per_tick or 0.0))
    h0 = max(0.0, min(1.0, float(start_health)))
    start, deploy = int(start_tick), max(0, int(deploy_ticks or 0))
    if capex < 0 or launch < 0 or opex < 0:
        raise ValueError("capex, launch_cost and opex_per_tick must be >= 0")
    if wear > 0:
        life = max(0, int(math.floor((h0 - WRECK_HEALTH) / wear + 1e-9)))
    else:
        life = None
    if lifetime_ticks is not None:
        life = int(lifetime_ticks) if life is None else min(life, int(lifetime_ticks))
    earn_from = start + deploy
    span = max(0, int(end_tick) - earn_from)
    n = span if life is None else min(span, life)
    deployed = earn_from < end_tick
    alive_at_end = deployed and (life is None or life > span)
    sum_scale = sum((h0 - wear * i) / h0 if (revenue_scales_with_health and h0 > 0) else 1.0 for i in range(n))
    gross = rev * sum_scale
    opex_total = opex * n
    mult = SALVAGE_VALUE_FACTOR * (OFF_EARTH_ACTIVE_MULT if (off_earth and infrastructure) else 1.0)
    if not deployed:
        end_health, appraisal_end = None, capex * SALVAGE_VALUE_FACTOR          # still a kit at match end
    elif alive_at_end:
        end_health = max(0.0, h0 - wear * span)
        appraisal_end = capex * mult * end_health * (WRECK_MULT if end_health <= WRECK_HEALTH else 1.0)
    else:
        end_health, appraisal_end = 0.0, 0.0                                    # worn out: a ~0 wreck
    outlay = capex + launch
    nev_end = gross - opex_total - outlay + appraisal_end

    payback_cash = payback_nev = None
    cum = 0.0
    for i in range(n):
        scale = (h0 - wear * i) / h0 if (revenue_scales_with_health and h0 > 0) else 1.0
        cum += rev * scale - opex
        if payback_cash is None and cum >= outlay:
            payback_cash = deploy + i + 1
        if payback_nev is None:
            h_i = max(0.0, h0 - wear * (i + 1))
            app = capex * mult * h_i * (WRECK_MULT if h_i <= WRECK_HEALTH else 1.0)
            if cum + app - outlay >= 0:
                payback_nev = deploy + i + 1
        if payback_cash is not None and payback_nev is not None:
            break
    if deployed and payback_nev is None and capex * mult * h0 - outlay >= 0:
        payback_nev = deploy

    break_even = (outlay + opex_total - appraisal_end) / (sum_scale if not revenue_scales_with_health or h0 > 0 else 1) \
        if sum_scale > 0 else None
    roi = nev_end / outlay if outlay > 0 else None
    if nev_end > 0 and payback_cash is not None:
        verdict = "accept"
    elif nev_end > 0:
        verdict = "marginal"   # NEV-positive only through the end-of-match appraisal
    else:
        verdict = "reject"
    notes = []
    if life is not None and not alive_at_end and deployed:
        notes.append(f"wears out after {life} ticks (tick {earn_from + life}), before match end: no end appraisal")
    if not deployed:
        notes.append("not earning before match end: only the kit appraisal (0.8x) remains")
    if break_even is not None and rev < break_even:
        notes.append(f"needs >= ${break_even:,.0f}/tick to break even on NEV by match end")
    return {
        "inputs": {"capex": capex, "launch_cost": launch, "revenue_per_tick": rev, "opex_per_tick": opex,
                   "wear_per_tick": wear, "start_health": h0, "start_tick": start, "deploy_ticks": deploy,
                   "off_earth": off_earth, "infrastructure": infrastructure,
                   "revenue_scales_with_health": revenue_scales_with_health},
        "ticks_left": max(0, int(end_tick) - start), "earning_from_tick": earn_from,
        "lifetime_ticks": life, "productive_ticks": n, "alive_at_end": alive_at_end,
        "end_health": None if end_health is None else round(end_health, 4),
        "gross_revenue": round(gross, 2), "opex_total": round(opex_total, 2),
        "net_cash_by_end": round(gross - opex_total - outlay, 2),
        "payback_ticks_cash": payback_cash, "payback_ticks_nev": payback_nev,
        "nev_impact": {"at_purchase": round(-outlay + capex * SALVAGE_VALUE_FACTOR, 2),
                       "when_deployed": round(-outlay + capex * mult * h0, 2) if deployed else None,
                       "at_match_end": round(nev_end, 2)},
        "appraisal_at_end": round(appraisal_end, 2),
        "break_even_revenue_per_tick": None if break_even is None else round(break_even, 6),
        "roi_nev": None if roi is None else round(roi, 4), "verdict": verdict, "notes": notes,
        "model": "NEV impact = revenue - opex - capex - launch + appraisal; appraisal = 0.8 x capex on Earth, "
                 "0.88 x capex x health off Earth (infrastructure), 0 once worn out",
    }


# ----------------------------------------------------------------------------- financing
def credit_cost(amount: float, ticks: int) -> dict:
    a, n = max(0.0, float(amount)), max(0, int(ticks))
    fee = a * CREDIT_FEE
    simple = a * CREDIT_INTEREST_PER_TICK * n
    compound = a * ((1.0 + CREDIT_INTEREST_PER_TICK) ** n - 1.0)
    return {"amount": a, "ticks": n, "fee": fee, "interest_simple": simple, "interest_compound": compound,
            "total_conservative": fee + max(simple, compound),
            "nev_hit_at_draw": fee}


_PROJECT_ALIASES = {"capex_usd": "capex", "launch_cost_usd": "launch_cost"}
_PROJECT_KEYS = ("capex", "revenue_per_tick", "opex_per_tick", "lifetime_ticks", "start_tick", "deploy_ticks",
                 "launch_cost", "wear_per_tick", "start_health", "off_earth", "infrastructure",
                 "revenue_scales_with_health")


def _project_kwargs(project: dict, tick: int) -> dict:
    kw = {}
    for k, v in project.items():
        k = _PROJECT_ALIASES.get(k, k)
        if k in _PROJECT_KEYS and v is not None:
            kw[k] = v
    if "capex" not in kw or "revenue_per_tick" not in kw:
        raise ValueError("project needs capex(_usd) and revenue_per_tick")
    kw.setdefault("start_tick", tick)
    return kw


def _company_numbers(state) -> dict:
    snap = _safe(state.cached_snapshot) or {}
    score = snap.get("score") or {}
    pulse = _safe(state.pulse) or {}
    cash = _safe(state.cash)
    if cash is None:
        cash = _f(score.get("cash"))
    debt = _f(pulse.get("credit_debt"))
    if debt is None:
        debt = _f(score.get("credit_debt"), _f(snap.get("credit_debt"), 0.0))
    tick = _safe(state.tick)
    if tick is None:
        tick = snap.get("tick") or 0
    orbit = bool(score.get("earth_orbit_achieved") or (snap.get("company") or {}).get("earth_orbit_achieved"))
    return {"cash": cash, "debt": debt or 0.0, "tick": int(tick), "earth_orbit_achieved": orbit}


def financing_options(state, project: Optional[dict] = None, need_usd: Optional[float] = None,
                      reserve_floor: float = DEFAULT_RESERVE_FLOOR) -> dict:
    """Credit-line economics versus a project's return.  Read-only: it never draws or repays."""
    c = _company_numbers(state)
    tick, cash, debt = c["tick"], c["cash"], c["debt"]
    left = max(0, MATCH_END_TICK - tick)
    ceiling = CREDIT_LINE_AFTER_ORBIT if c["earth_orbit_achieved"] else CREDIT_LINE_BASE
    available = max(0.0, ceiling - debt)
    out: dict = {
        "tick": tick, "ticks_left": left, "cash": cash, "debt": debt, "reserve_floor": reserve_floor,
        "credit_line": {"ceiling": ceiling, "available": available, "fee": CREDIT_FEE,
                        "interest_per_tick": CREDIT_INTEREST_PER_TICK,
                        "ceiling_rule": "$1M base, $2.5M once earth_orbit_achieved"},
        "gate": "draw_credit is in the policy gate's blocked_kinds: only a human can enable it. This tool "
                "reports; it never draws.",
        "cost_table": [],
    }
    for amt in sorted({100_000.0, 250_000.0, 500_000.0, available}):
        if amt <= 0 or amt > available:
            continue
        cc = credit_cost(amt, left)
        out["cost_table"].append({"amount": amt, "held_to_match_end_cost": round(cc["total_conservative"], 2),
                                  "cost_pct": round(cc["total_conservative"] / amt * 100, 1),
                                  "cost_per_tick": round(amt * CREDIT_INTEREST_PER_TICK, 2)})
    if debt > 0:
        spare = max(0.0, (cash or 0.0) - reserve_floor)
        pay = min(debt, spare)
        out["repay"] = {"suggested_amount": round(pay, 2),
                        "interest_saved_by_end": round(pay * ((1 + CREDIT_INTEREST_PER_TICK) ** left - 1), 2),
                        "note": "repay_credit is NEV-neutral today and stops interest; keep the reserve floor"}

    recommend, reasons = False, []
    shortfall = None
    if project is not None:
        econ = project_economics(**_project_kwargs(project, tick))
        need = econ["inputs"]["capex"] + econ["inputs"]["launch_cost"]
        out["project"] = {k: econ[k] for k in ("nev_impact", "payback_ticks_cash", "payback_ticks_nev", "verdict",
                                                 "productive_ticks", "break_even_revenue_per_tick")}
    else:
        econ, need = None, _f(need_usd)
    if need is not None:
        shortfall = max(0.0, need - max(0.0, (cash or 0.0) - reserve_floor))
        out["need"] = need
    out["shortfall"] = shortfall
    if econ is None:
        reasons.append("no project given: credit has no return to pay for it (fee + interest is a pure NEV loss)")
    elif shortfall == 0:
        reasons.append("fund it from cash above the reserve floor; credit would only add cost")
    elif shortfall > available:
        reasons.append(f"shortfall ${shortfall:,.0f} exceeds the available credit ${available:,.0f}")
    else:
        pb = econ["payback_ticks_cash"]
        hold = pb if pb is not None else left
        cc = credit_cost(shortfall, hold)
        gain = econ["nev_impact"]["at_match_end"]
        out["credit_for_shortfall"] = {"amount": shortfall, "repay_after_ticks": hold,
                                       "cost": round(cc["total_conservative"], 2),
                                       "project_nev_gain_at_end": gain,
                                       "net_after_credit": round(gain - cc["total_conservative"], 2)}
        if pb is None:
            reasons.append("project never pays back in cash before match end: debt would be carried to the end")
        elif gain - cc["total_conservative"] < CREDIT_SAFETY_MULTIPLE * cc["total_conservative"]:
            reasons.append(f"project gain ${gain:,.0f} does not clear credit cost ${cc['total_conservative']:,.0f} "
                           f"by {CREDIT_SAFETY_MULTIPLE:g}x")
        else:
            recommend = True
            reasons.append(f"project gain ${gain:,.0f} beats credit cost ${cc['total_conservative']:,.0f} "
                           f"(repaid after {hold} ticks) by more than {CREDIT_SAFETY_MULTIPLE:g}x")
    out["recommend_draw"] = recommend
    out["reasons"] = reasons
    out["recommendation"] = (f"Credit is justified for ${shortfall:,.0f}, but draw_credit is blocked: a human must "
                             f"enable it and repay at the payback tick." if recommend else
                             "Do not draw credit.")
    return out


# ----------------------------------------------------------------------------- tools
def _resolve_blueprint(state, ref: Optional[str]) -> Optional[dict]:
    if not ref:
        return None
    snap = _safe(state.cached_snapshot) or {}
    bps = snap.get("blueprints") or {}
    if ref in bps:
        return bps[ref]
    return next((bp for bp in bps.values() if isinstance(bp, dict) and bp.get("name") == ref), None)


def _our_beamed_mwh(state, price: Optional[float], window: int = 10) -> float:
    """Our current beamed output (MWh/tick) from the cumulative revenue counter over the last ``window`` ticks."""
    if not price:
        return 0.0
    conn = state.store.conn
    last = conn.execute("SELECT tick, beamed_power_revenue_usd AS b FROM telemetry_pulses "
                        "ORDER BY tick DESC, seq DESC LIMIT 1").fetchone()
    if last is None or last["b"] is None:
        return 0.0
    first = conn.execute("SELECT tick, beamed_power_revenue_usd AS b FROM telemetry_pulses WHERE tick <= ? "
                         "ORDER BY tick DESC, seq DESC LIMIT 1", (int(last["tick"]) - window,)).fetchone()
    if first is None or first["b"] is None or int(last["tick"]) <= int(first["tick"]):
        return 0.0
    per_tick = (float(last["b"]) - float(first["b"])) / (int(last["tick"]) - int(first["tick"]))
    return max(0.0, per_tick / price)


def finance_tools(state, reserve_floor: float = DEFAULT_RESERVE_FLOOR) -> list[ToolSpec]:
    def now_tick() -> int:
        t = _safe(state.tick)
        return int(t) if t is not None else int((_safe(state.cached_snapshot) or {}).get("tick") or 0)

    def beamed_estimate(b: dict) -> dict:
        gen = _f(b.get("gen_kw"))
        if gen is None:
            bp = _resolve_blueprint(state, b.get("blueprint"))
            if bp is None:
                raise ValueError("give gen_kw or a known blueprint (id or name)")
            gen = transmitter_kw(bp)
        if not b.get("node_id"):
            raise ValueError("node_id is required")
        sector = sector_from_macro(_safe(lambda: state.market("macro")), "beamed_energy")
        price = _f((sector or {}).get("clearing_price_usd"))
        ours = _f(b.get("our_supply_mwh"))
        if ours is None:
            ours = _safe(lambda: _our_beamed_mwh(state, price), 0.0) or 0.0
        out = estimate_beamed_revenue(gen, b["node_id"], sector, now_tick(), int(b.get("count") or 1),
                                      float(b.get("health", 1.0)), ours)
        out["macro_tick"] = (_safe(lambda: state.market("macro")) or {}).get("tick")
        if sector is None:
            out["warning"] = "no macro snapshot: used the base price and the modelled demand capacity"
        return out

    def project_tool(a: dict) -> Any:
        if _f(a.get("capex_usd")) is None:
            raise ValueError("capex_usd (number) is required")
        rev = _f(a.get("revenue_per_tick"))
        beamed = None
        if rev is None:
            if not isinstance(a.get("beamed"), dict):
                raise ValueError("give revenue_per_tick or beamed={gen_kw|blueprint, node_id, count}")
            beamed = beamed_estimate(a["beamed"])
            rev = beamed["marginal_revenue_per_tick"]
        kw = {k: a[k] for k in ("opex_per_tick", "lifetime_ticks", "deploy_ticks", "wear_per_tick", "start_health",
                                "off_earth", "infrastructure", "revenue_scales_with_health") if a.get(k) is not None}
        out = project_economics(float(a["capex_usd"]), rev, start_tick=int(a.get("start_tick") or now_tick()),
                                launch_cost=float(a.get("launch_cost_usd") or 0.0), **kw)
        if beamed is not None:
            out["beamed_estimate"] = beamed
        return out

    def financing_tool(a: dict) -> Any:
        proj = a.get("project")
        if proj is not None and not isinstance(proj, dict):
            raise ValueError("project must be an object")
        return financing_options(state, project=proj, need_usd=_f(a.get("need_usd")),
                                 reserve_floor=float(a.get("reserve_floor") or reserve_floor))

    S, I, N, B = {"type": "string"}, {"type": "integer"}, {"type": "number"}, {"type": "boolean"}
    beamed_props = {"gen_kw": N, "blueprint": S, "node_id": S, "count": I, "health": N, "our_supply_mwh": N}
    project_props = {"capex_usd": N, "revenue_per_tick": N, "opex_per_tick": N, "launch_cost_usd": N,
                     "deploy_ticks": I, "lifetime_ticks": I, "wear_per_tick": N, "start_health": N, "start_tick": I,
                     "off_earth": B, "infrastructure": B, "revenue_scales_with_health": B}
    specs = [
        ("nev_breakdown",
         "Our Net Economic Value decomposed exactly as the server scores it (cash + escrow + fleet + "
         "infrastructure + pads/boosters + inventory - debt), the residual against the reported NEV, a "
         "per-asset re-appraisal (fleet 0.8x cost x health, off-Earth infrastructure 0.88x, kits 0.8x, wrecks ~0), "
         "the NEV lost to wear per tick, and the levers that move NEV.",
         _schema(), lambda a: nev_breakdown(state)),
        ("project_economics",
         "Cash payback and NEV impact (at purchase, when deployed, at match end) of a capex project, with the "
         "break-even revenue per tick. capex_usd = appraised hardware cost; launch_cost_usd = propellant and "
         "expended vehicle (sunk). Give revenue_per_tick, or beamed={gen_kw|blueprint, node_id, count} to "
         "estimate it from the live beamed-energy market (marginal revenue after the price drop we cause).",
         _schema({**project_props, "beamed": {"type": "object", "properties": beamed_props,
                                              "additionalProperties": False}}, ["capex_usd"]), project_tool),
        ("financing_options",
         "Credit line economics (2% fee + 0.015%/tick to match end) against a project's return; repay advice "
         "for existing debt. Recommends a draw only when the project clearly beats the credit cost; draw_credit "
         "stays blocked by the gate (human only).",
         _schema({"project": {"type": "object", "properties": project_props, "additionalProperties": False},
                  "need_usd": N, "reserve_floor": N}), financing_tool),
        ("estimate_beamed_revenue",
         "Beamed-energy revenue per tick for solar_power_transmitter capacity at an Earth orbital node "
         "(measured MWh/tick for LEO, SSO, MEO; theory for GEO), priced on the live macro curve "
         "P = base/(1 + 0.65 Q/Q_cap) including the price drop on our existing output.",
         _schema(beamed_props, ["node_id"]), beamed_estimate),
    ]
    return [ToolSpec(name, desc, schema, _wrap(fn)) for name, desc, schema, fn in specs]
