"""Repair planning: when to send ``repair_assembly`` for each asset, and what blocks it.

Read-only.  Requirements were learned from the repair receipts of an earlier company
(data/groundseg.sqlite3):

* success: "robotic repair restored asm-37304 to 55% (+25%, 15.0 kWh, 0.78t parts, 0.15t avionics)"
  -- one repair adds at most +25% health (capped at 100%); parts/power scale with the gain
  (+14% took 8.1 kWh and 0.42t parts; 0.98t parts were seen on other +25% repairs).
* "off-Earth repair at '<node>' requires co-located robotic capability (Fabricator, ShipyardCore,
  or FrameMobile rover)"
* "off-Earth robotic repair at '<node>' requires 0.78t structural_parts (have 12.67t) + 0.15t avionics
  (have 0.12t)"  /  "... requires 15.0 kWh power (have 0.0 kWh battery + 0.0 kWh grid)"
* "<asm> suffered catastrophic structural failure (health <= 5%) and cannot be field-repaired"
* "cannot repair assembly while in transit"
* on Earth the pad repairs for cash (schema: "$0 cash when local structural_parts are present").
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Optional

from .digest import asset_metrics
from .tools import ToolSpec, _schema, _wrap

REPAIR_AT = 0.60            # recommended trigger health
MAX_GAIN = 0.25             # one repair adds at most +25% health
WRECK_HEALTH = 0.05         # <= 5%: cannot be field-repaired
# per +25% (scale linearly with the actual gain)
PARTS_T_PER_25 = 0.78
PARTS_T_PER_25_WORST = 0.98
AVIONICS_T_PER_25 = 0.15
KWH_PER_25 = 15.0
REPAIR_MODULES = {"fabricator", "shipyard_core"}
REPAIR_FRAMES = {"frame_mobile"}
STALE_TICKS = 50            # telemetry-only assets older than this are ignored (likely destroyed)

CAPABILITY_BLOCKER = "deploy a Fabricator/ShipyardCore here"
PARTS_BLOCKER = "ship structural_parts/avionics via kit/transfer_cargo"


def _num(x: Any) -> Optional[float]:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _is_earth(node: Optional[str]) -> bool:
    return bool(node) and str(node).startswith("earth")


def blueprint_can_repair(bp: Optional[dict]) -> bool:
    if not isinstance(bp, dict):
        return False
    mods = {str(m).lower() for m in (bp.get("modules") or [])}
    return bool(mods & REPAIR_MODULES) or str(bp.get("frame") or "").lower() in REPAIR_FRAMES


def repair_needs(health: Optional[float]) -> dict:
    """Materials/power for one repair started at ``health`` (gain capped at +25% and 100%)."""
    h = REPAIR_AT if health is None else max(0.0, min(1.0, health))
    gain = max(0.0, min(MAX_GAIN, 1.0 - h))
    f = gain / MAX_GAIN
    return {"health_gain": round(gain, 4), "structural_parts_t": round(PARTS_T_PER_25 * f, 3),
            "structural_parts_t_worst": round(PARTS_T_PER_25_WORST * f, 3),
            "avionics_t": round(AVIONICS_T_PER_25 * f, 3), "power_kwh": round(KWH_PER_25 * f, 1)}


class RepairPlanner:
    """Builds a per-asset repair plan from a GameState-like object (duck-typed: ``cached_snapshot``
    or ``snapshot``, ``asset_series``, optionally ``asset_latest`` and ``tick``).  Never pulls a
    metered snapshot."""

    def __init__(self, state):
        self.state = state

    # -------------------------------------------------------------- inputs
    def _snapshot(self) -> dict:
        fn = getattr(self.state, "cached_snapshot", None)
        snap = fn() if callable(fn) else None
        return snap if isinstance(snap, dict) else {}

    def _latest(self) -> dict:
        fn = getattr(self.state, "asset_latest", None)
        try:
            out = fn() if callable(fn) else {}
        except Exception:
            out = {}
        return out if isinstance(out, dict) else {}

    def _now(self, snap: dict, latest: dict) -> Optional[int]:
        fn = getattr(self.state, "tick", None)
        t = None
        try:
            t = fn() if callable(fn) else None
        except Exception:
            t = None
        cands = [x for x in [t, snap.get("tick")] + [d.get("tick") for d in latest.values() if isinstance(d, dict)]
                 if _num(x) is not None]
        return int(max(float(x) for x in cands)) if cands else None

    @staticmethod
    def _assemblies(snap: dict) -> dict:
        a = snap.get("assemblies")
        if not isinstance(a, dict):
            a = (snap.get("company") or {}).get("assemblies") if isinstance(snap.get("company"), dict) else None
        return a if isinstance(a, dict) else {}

    @staticmethod
    def _blueprints(snap: dict) -> dict:
        b = snap.get("blueprints")
        return b if isinstance(b, dict) else {}

    # ---------------------------------------------------------------- plan
    def plan(self, node: Optional[str] = None) -> list[dict]:
        snap = self._snapshot()
        latest = self._latest()
        now = self._now(snap, latest)
        asms = self._assemblies(snap)
        bps = self._blueprints(snap)
        kits = snap.get("payload_kits") if isinstance(snap.get("payload_kits"), dict) else {}
        kit_bp_by_label = {str(k.get("label")): k.get("blueprint_id") for k in kits.values()
                           if isinstance(k, dict) and k.get("label")}
        invs = snap.get("inventories") if isinstance(snap.get("inventories"), dict) else {}

        # merge: snapshot gives blueprint, telemetry gives the freshest health/node
        assets: dict[str, dict] = {}
        for aid, a in asms.items():
            if isinstance(a, dict):
                assets[str(aid)] = {"label": a.get("label"), "blueprint_id": a.get("blueprint_id"),
                                    "node_id": a.get("node_id"), "health": _num(a.get("health")),
                                    "in_transit": bool(a.get("in_transit")), "battery_kwh": _num(a.get("battery_kwh"))}
        for aid, d in latest.items():
            if not isinstance(d, dict):
                continue
            if aid not in assets:
                if now is not None and _num(d.get("tick")) is not None and now - float(d["tick"]) > STALE_TICKS:
                    continue
                assets[aid] = {"label": d.get("label"), "blueprint_id": kit_bp_by_label.get(str(d.get("label"))),
                               "node_id": None, "health": None, "in_transit": False, "battery_kwh": None}
            e = assets[aid]
            for k in ("node_id", "label"):
                if d.get(k) is not None:
                    e[k] = d[k]
            if _num(d.get("health")) is not None:
                e["health"] = _num(d["health"])
            if d.get("in_transit") is not None:
                e["in_transit"] = bool(d["in_transit"])
            if _num(d.get("battery_kwh")) is not None:
                e["battery_kwh"] = _num(d["battery_kwh"])

        capable_at: dict[str, list[str]] = {}
        for aid, e in assets.items():
            if e.get("node_id") and not e.get("in_transit") and blueprint_can_repair(bps.get(e.get("blueprint_id"))) \
                    and (e.get("health") is None or e["health"] > WRECK_HEALTH):
                capable_at.setdefault(str(e["node_id"]), []).append(aid)
        pending_kits: dict[str, list[str]] = {}
        for kid, k in kits.items():
            if isinstance(k, dict) and k.get("node_id") and blueprint_can_repair(bps.get(k.get("blueprint_id"))):
                pending_kits.setdefault(str(k["node_id"]), []).append(str(kid))

        out = []
        for aid in sorted(assets):
            e = assets[aid]
            nid = e.get("node_id")
            if node and nid != node:
                continue
            try:
                m = asset_metrics(self.state.asset_series(aid))
            except Exception:
                m = asset_metrics([])
            health = e.get("health") if e.get("health") is not None else m.get("health")
            wear = m.get("wear_per_tick")
            out.append(self._row(aid, e, nid, health, wear, m.get("samples", 0), now, bps, capable_at,
                                 pending_kits, invs))
        out.sort(key=lambda r: (r["ticks_to_5pct"] if r["ticks_to_5pct"] is not None else math.inf, r["assembly_id"]))
        return out

    def _row(self, aid, e, nid, health, wear, samples, now, bps, capable_at, pending_kits, invs) -> dict:
        def ticks_to(level: float) -> Optional[float]:
            if health is None:
                return None
            if health <= level:
                return 0.0
            if not wear or wear <= 1e-9:
                return None
            return round((health - level) / wear, 1)

        earth = _is_earth(nid)
        wrecked = health is not None and health <= WRECK_HEALTH
        t_rep = ticks_to(REPAIR_AT)
        rec_tick = None
        if now is not None and t_rep is not None:
            rec_tick = int(now + math.ceil(t_rep))
        needs = repair_needs(min(health, REPAIR_AT) if health is not None else None)
        repairers = [a for a in capable_at.get(str(nid), [])] if nid else []
        inv = invs.get(nid) if nid and isinstance(invs.get(nid), dict) else None
        local = None
        if inv is not None:
            local = {k: round(float(inv.get(k) or 0.0), 3) for k in ("structural_parts", "avionics")}

        blockers: list[str] = []
        if wrecked:
            blockers.append("wreck: health <= 5% cannot be field-repaired (scrap/salvage instead)")
        if e.get("in_transit"):
            blockers.append("in transit: cannot repair until arrived")
        if not earth and nid:
            if not repairers:
                kits_here = pending_kits.get(str(nid), [])
                blockers.append(CAPABILITY_BLOCKER + (f" (repair-capable kit {', '.join(kits_here)} at node: deploy_kit it)"
                                                      if kits_here else ""))
            parts_ok = local is not None and local["structural_parts"] >= needs["structural_parts_t"]
            av_ok = local is not None and local["avionics"] >= needs["avionics_t"]
            if not (parts_ok and av_ok):
                have = "not visible" if local is None else \
                    f"have {local['structural_parts']:.2f}t parts, {local['avionics']:.2f}t avionics"
                blockers.append(f"{PARTS_BLOCKER} (need ~{needs['structural_parts_t']:.2f}t parts + "
                                f"{needs['avionics_t']:.2f}t avionics; {have})")
            batt = e.get("battery_kwh")
            if batt is not None and batt < needs["power_kwh"]:
                blockers.append(f"power: need {needs['power_kwh']:.0f} kWh, battery {batt:.0f} kWh")
        bp = bps.get(e.get("blueprint_id")) if isinstance(bps.get(e.get("blueprint_id")), dict) else {}
        return {
            "assembly_id": aid, "label": e.get("label"), "node_id": nid, "blueprint": bp.get("name"),
            "health": None if health is None else round(health, 4),
            "wear_per_tick": wear, "samples": samples,
            "ticks_to_50pct": ticks_to(0.50), "ticks_to_5pct": ticks_to(WRECK_HEALTH),
            "wrecked": wrecked, "earth_pad_repair": earth,
            "repair_capable_here": repairers, "pending_repair_kits_here": pending_kits.get(str(nid), []) if nid else [],
            "local_inventory": local, "needs_per_repair": needs,
            "repair_at_health": REPAIR_AT, "recommended_repair_tick": rec_tick,
            "action": {"kind": "repair_assembly", "assembly_id": aid},
            "blockers": blockers, "ready": not blockers and not wrecked,
        }


def _plan_of(p: Any, node: Optional[str] = None) -> list[dict]:
    if isinstance(p, list):
        return [r for r in p if isinstance(r, dict) and (node is None or r.get("node_id") == node)]
    planner = p if isinstance(p, RepairPlanner) else RepairPlanner(p)
    return planner.plan(node)


def repair_text(p: Any, node: Optional[str] = None) -> str:
    """One short digest block (< 600 chars).  ``p``: a plan list, a RepairPlanner or a GameState."""
    try:
        rows = _plan_of(p, node)
    except Exception as e:
        return f"Repairs: unavailable ({type(e).__name__})"[:599]
    rows = [r for r in rows if r.get("health") is not None and (r.get("health") < 0.999 or r.get("wear_per_tick"))]
    if not rows:
        return "Repairs: no wearing assets."
    lines = ["Repairs (repair_assembly at ~60%):"]
    for r in rows:
        h = f"{r['health'] * 100:.0f}%"
        w = f"{r['wear_per_tick'] * 100:.2f}%/t" if r.get("wear_per_tick") else "no wear"
        t5 = f" 5%@+{r['ticks_to_5pct']:.0f}t" if r.get("ticks_to_5pct") is not None else ""
        when = f" fix@t{r['recommended_repair_tick']}" if r.get("recommended_repair_tick") is not None else ""
        st = "READY" if r.get("ready") else ("WRECK" if r.get("wrecked") else
                                              "blk:" + ("no-fab" if any(CAPABILITY_BLOCKER in b for b in r["blockers"])
                                                        else "") + ("+parts" if any(PARTS_BLOCKER in b for b in r["blockers"])
                                                                    else ""))
        lines.append(f"{r['assembly_id']}@{r.get('node_id')} {h} {w}{t5}{when} {st}")
    text = "\n".join(lines)
    if len(text) >= 600:
        text = text[:590].rsplit("\n", 1)[0] + "\n..."
    return text


def repair_tools(p: Any) -> list[ToolSpec]:
    """``repair_plan`` read tool.  ``p``: a RepairPlanner or a GameState."""
    planner = p if isinstance(p, RepairPlanner) else RepairPlanner(p)

    def repair_plan(a: dict) -> Any:
        node = a.get("node") or None
        rows = planner.plan(node)
        return {"node": node, "repair_at_health": REPAIR_AT, "max_gain_per_repair": MAX_GAIN,
                "requirements": "off-Earth: co-located Fabricator/ShipyardCore/FrameMobile asset; ~0.78-0.98t "
                                "structural_parts + 0.15t avionics + 15 kWh per +25% at the node; not in transit; "
                                "health > 5%. Earth: pad repair for cash.",
                "assets": rows}

    return [ToolSpec("repair_plan",
                     "Per-asset repair plan: health, wear/tick, ticks to 50%/5%, co-located repair capability, local "
                     "parts, recommended repair tick, the repair_assembly action JSON, and blockers. Optional node.",
                     _schema({"node": {"type": "string", "description": "node id, e.g. leo_return"}}),
                     _wrap(repair_plan))]
