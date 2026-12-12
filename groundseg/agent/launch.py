"""Launch planner: turns "put these kits in that orbit" into a checked, ordered action batch.

Read-only.  ``LaunchPlanner.plan`` never sends anything: it resolves the vehicle (an idle assembly
on the pad, or a ``build_assembly``), checks the kits (known, stowed at the spaceport, within the
vehicle's cargo capacity), buys the missing propellant (``spot_trade``, <= 500 t each), refuels,
solves the launch azimuth and ends with ``launch_transit`` (``weather_override`` false).  The
``deploy_kit`` actions to run after arrival come back separately as ``followups``.

Surface launches only reach LOW parking shells (leo_equatorial, leo_return, leo_freeflyer, sso_polar);
the server rejects e.g. ``earth_wallops -> meo_ring`` ("stage through low parking orbit first").  For a
higher destination the batch launches to the cheapest parking shell (launch plane change + onward Δv)
and the followups start with the onward ``launch_transit`` (parking -> destination, ``tof_hours``,
same ``kits``), then the ``deploy_kit`` actions.  The onward leg's propellant is checked with the
server's rule (see ``missionops``).  A bound ascent program is required ("no hidden autopilot"); its
``bind_flight_software`` is an Engineering action, so it comes back in ``prerequisites``.

Kits, launch history and $/t are parsed from action-receipt summaries, e.g.

    packed payload kit 'sunsat1-k1' (kit-37533, blueprint SunSat-1, 7.8t) at earth_vandenberg for $102120
    built 'heavy-2' (asm-37519) at earth_vandenberg for $308155
    bought 348.00t lox at earth_vandenberg for $54012 ($155/t)
    ORBIT ACHIEVED (flt-37542): ... | az=189.3°, inc=97.6° (...) | payload 23.4t, fuel rem 35.3t
    deployed kit kit-37533 as 'sun-a' (asm-37553) at sso_polar
    WEATHER SCRUB at 'earth_vandenberg' ... next_clear_eta=3 ticks ...
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from ..astro.launch import EARTH_SHELLS, solve_azimuth
from ..daemon.control import propellant_requirements
from .missionops import (choose_parking, has_propulsion, is_low_parking, onward_dv_ms, onward_leg_budget,
                         onward_tof_hours)
from .state import GameState
from .tools import ToolSpec, _schema, _wrap

MAX_SPOT_TRADE_T = 500.0
DEBRIS_RISK_PCT = 50.0
EARTH_RADIUS_KM = 6378.0  # catalog orbital_elements.a for Earth-parent nodes is from Earth's centre
PROPELLANTS = ("lox", "lch4", "lh2", "rp1", "xenon")
_ALL_RECEIPTS = 1_000_000

_PACK_RE = re.compile(r"packed payload kit '(?P<label>[^']*)' \((?P<id>kit-[^,\s)]+), blueprint (?P<bp>[^,]+), "
                      r"(?P<mass>[\d.]+)\s*t\) at (?P<node>[\w-]+)")
_DEPLOY_RE = re.compile(r"deployed kit (?P<id>\S+) as")
_BUILD_RE = re.compile(r"built '(?P<label>[^']*)' \((?P<id>[^)]+)\) at (?P<node>[\w-]+) for \$(?P<cost>[\d,.]+)")
_BUY_RE = re.compile(r"bought (?P<t>[\d.]+)\s*t (?P<com>\w+) at (?P<node>[\w-]+) for \$(?P<cost>[\d,.]+)")
_FLIGHT_RE = re.compile(r"\((?P<flt>flt-[\w-]+)\)")
_PAYLOAD_RE = re.compile(r"payload (?P<t>[\d.]+)\s*t")
_INC_RE = re.compile(r"inc=(?P<a>[\d.]+)°?(?:\s*->\s*(?P<t>[\d.]+)°?)?")
_SITE_RE = re.compile(r" at (?P<node>[a-z][a-z0-9_]*)(?=\s|$)")
_LAUNCH_FAIL_RE = re.compile(r"LAUNCH FAIL|ASCENT FAIL|VEHICLE LOST|ORBIT NOT ACHIEVED|FAILED TO ORBIT|\bRUD\b")


def _num(x: Any) -> Optional[float]:
    try:
        v = float(str(x).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "lv"


def _split(total: float, cap: float = MAX_SPOT_TRADE_T) -> list[float]:
    """Even split of ``total`` tonnes into chunks of at most ``cap``."""
    n = max(1, math.ceil(total / cap - 1e-9))
    each = round(total / n, 2)
    parts = [each] * (n - 1) + [round(total - each * (n - 1), 2)]
    return [min(cap, p) for p in parts if p > 0]


@dataclass
class LaunchPlan:
    ok: bool
    problems: list[str]
    actions: list[dict]
    followups: list[dict]  # deploy_kit actions to run after arrival
    est_cost: float
    payload_t: float
    vehicle: str
    destination: str
    azimuth_deg: float | None
    weather: dict
    notes: list[str] = field(default_factory=list)
    # actions other departments must send (and see confirmed) before ``actions`` (e.g. Engineering's
    # bind_flight_software); never mixed into ``actions`` because Launch does not own them
    prerequisites: list[dict] = field(default_factory=list)
    launch_node: str = ""  # where launch_transit actually goes (a low parking shell for high destinations)

    def to_dict(self) -> dict:
        return asdict(self)


class LaunchPlanner:
    def __init__(self, state: GameState):
        self.state = state

    # ------------------------------------------------------------ inputs
    def _receipts(self) -> list[dict]:
        return self.state.receipts(0, limit=_ALL_RECEIPTS)

    def _snapshot(self) -> dict:
        snap = None
        try:
            snap = self.state.snapshot()
        except Exception:  # metered pull failed: fall back to the cache
            snap = None
        if not isinstance(snap, dict):
            snap = self.state.cached_snapshot()
        return snap if isinstance(snap, dict) else {}

    def _flight_destinations(self) -> dict[str, str]:
        try:
            rows = self.state.store.conn.execute("SELECT id, to_node FROM flights").fetchall()
        except Exception:
            return {}
        return {r["id"]: r["to_node"] for r in rows if r["to_node"]}

    def _queued_launch_kits(self) -> list[tuple[int, list[str]]]:
        """(created_tick, kits) of launch_transit actions the server accepted (outbox status 'queued')."""
        try:
            rows = self.state.store.conn.execute(
                "SELECT created_tick, actions FROM outbox WHERE status='queued' AND actions LIKE '%launch_transit%'"
            ).fetchall()
        except Exception:
            return []
        out = []
        for r in rows:
            try:
                actions = json.loads(r["actions"])
            except (TypeError, ValueError):
                continue
            for a in actions if isinstance(actions, list) else []:
                if isinstance(a, dict) and a.get("kind") == "launch_transit" and a.get("kits"):
                    kits = a["kits"] if isinstance(a["kits"], list) else [a["kits"]]
                    out.append((int(r["created_tick"] or 0), [str(k) for k in kits]))
        return out

    # -------------------------------------------------------------- kits
    def kits(self) -> dict[str, dict]:
        """Stowed kits, keyed by id and by label: {"id","label","blueprint","mass_t","node"}."""
        receipts = self._receipts()
        packed: dict[str, dict] = {}
        packed_tick: dict[str, int] = {}
        gone: set[str] = set()
        launch_ticks: list[int] = []
        for r in receipts:
            s = r.get("summary") or ""
            m = _PACK_RE.search(s)
            if m and r.get("ok", True):
                kid = m.group("id")
                packed[kid] = {"id": kid, "label": m.group("label"), "blueprint": m.group("bp").strip(),
                               "mass_t": float(m.group("mass")), "node": m.group("node")}
                packed_tick[kid] = int(r.get("tick") or 0)
                gone.discard(kid)
                continue
            m = _DEPLOY_RE.search(s)
            if m and s.startswith("deployed kit") and r.get("ok", True):
                gone.add(m.group("id"))
                continue
            if self._launch_outcome(r) is not None:
                launch_ticks.append(int(r.get("tick") or 0))
        # kits that rode on a launch the server accepted, which then flew (success or loss)
        by_label = {k["label"]: kid for kid, k in packed.items() if k["label"]}
        for created, kit_refs in self._queued_launch_kits():
            if not any(t >= created for t in launch_ticks):
                continue
            for ref in kit_refs:
                kid = ref if ref in packed else by_label.get(ref)
                if kid and packed_tick.get(kid, 0) <= created:
                    gone.add(kid)
        # the compact snapshot, when it lists kits, has the authoritative node
        snap_kits = (self.state.cached_snapshot() or {}).get("payload_kits")
        if isinstance(snap_kits, dict):
            for kid, info in snap_kits.items():
                if not isinstance(info, dict) or kid in gone:
                    continue
                node = info.get("node_id") or info.get("node")
                if kid in packed:
                    if node:
                        packed[kid]["node"] = node
                else:
                    packed[kid] = {"id": kid, "label": info.get("label") or "",
                                   "blueprint": info.get("blueprint") or info.get("blueprint_id") or "?",
                                   "mass_t": _num(info.get("mass_t") or info.get("mass")) or 0.0, "node": node}
        out: dict[str, dict] = {}
        for kid, k in packed.items():
            if kid in gone:
                continue
            out[kid] = k
        for kid, k in list(out.items()):
            if k["label"] and k["label"] not in out:
                out[k["label"]] = k
        return out

    # ----------------------------------------------------------- history
    @staticmethod
    def _launch_outcome(r: dict) -> Optional[bool]:
        """True/False for a launch success/failure receipt, None for anything else."""
        s = r.get("summary") or ""
        if s.startswith("WEATHER SCRUB"):
            return None
        if s.startswith("ORBIT ACHIEVED"):
            return True
        if _FLIGHT_RE.search(s):
            return bool(r.get("ok")) and "ACHIEVED" in s.upper()
        if not r.get("ok") and _LAUNCH_FAIL_RE.search(s):
            return False
        return None

    def history(self) -> dict:
        receipts = self._receipts()
        flight_dest = self._flight_destinations()
        launches: list[dict] = []
        scrubs = 0
        pending_cost = 0.0
        sites: list[tuple[int, str]] = []  # (receipt index, node) of deploys/scraps, for destination fallback
        for i, r in enumerate(receipts):
            s = r.get("summary") or ""
            if s.startswith("WEATHER SCRUB"):
                scrubs += 1
                continue
            outcome = self._launch_outcome(r)
            if outcome is not None:
                fm = _FLIGHT_RE.search(s)
                pm = _PAYLOAD_RE.search(s)
                flt = fm.group("flt") if fm else None
                dest = flight_dest.get(flt) if flt else None
                if not dest:
                    im = _INC_RE.search(s)
                    if im:
                        target = float(im.group("t") or im.group("a"))
                        dest = next((n for n, (_, inc) in EARTH_SHELLS.items() if abs(inc - target) < 0.15), None)
                launches.append({"tick": r.get("tick"), "flight_id": flt, "success": outcome, "destination": dest,
                                 "payload_t": float(pm.group("t")) if pm else 0.0, "cost": round(pending_cost, 2),
                                 "_idx": i})
                pending_cost = 0.0
                continue
            if not r.get("ok", True):
                continue
            m = _BUILD_RE.search(s)
            if m and s.startswith("built "):
                pending_cost += _num(m.group("cost")) or 0.0
                continue
            m = _BUY_RE.search(s)
            if m and s.startswith("bought ") and m.group("com") in PROPELLANTS:
                pending_cost += _num(m.group("cost")) or 0.0
                continue
            if s.startswith("deployed kit") or s.startswith("scrapped "):
                m = _SITE_RE.search(s)
                if m:
                    sites.append((i, m.group("node")))
        # destination fallback: first deploy/scrap after the launch and before the next one
        for j, L in enumerate(launches):
            if not L["destination"]:
                nxt = launches[j + 1]["_idx"] if j + 1 < len(launches) else len(receipts)
                L["destination"] = next((n for i, n in sites if L["_idx"] < i < nxt), None) or "unknown"
        for L in launches:
            L.pop("_idx", None)

        def summarise(ls: list[dict]) -> dict:
            ok = [x for x in ls if x["success"]]
            pay = sum(x["payload_t"] for x in ok)
            cost = sum(x["cost"] for x in ok if x["payload_t"] > 0)
            return {"launches": len(ls), "successes": len(ok), "failures": len(ls) - len(ok),
                    "success_rate": round(len(ok) / len(ls), 4) if ls else None,
                    "payload_t": round(pay, 2),
                    "avg_cost_per_t": round(cost / pay, 2) if pay > 0 else None}

        by_dest: dict[str, list[dict]] = {}
        for L in launches:
            by_dest.setdefault(L["destination"], []).append(L)
        out = summarise(launches)
        out["scrubs"] = scrubs
        out["by_destination"] = {d: summarise(ls) for d, ls in sorted(by_dest.items())}
        out["recent"] = launches[-10:]
        return out

    # ------------------------------------------------------------ window
    def window(self) -> dict:
        pulse = self.state.pulse() or {}
        w = pulse.get("home_weather") if isinstance(pulse, dict) else None
        tick = pulse.get("tick") if isinstance(pulse, dict) else None
        if not isinstance(w, dict) or not w:
            hs = (self.state.cached_snapshot() or {}).get("home_spaceport") or {}
            w = hs.get("weather") if isinstance(hs, dict) else None
            w = w if isinstance(w, dict) else {}
        clearance = w.get("clearance")
        return {"spaceport": w.get("spaceport_id") or pulse.get("home_spaceport_id"),
                "tick": tick, "clearance": clearance,
                "next_clear_eta_ticks": w.get("next_clear_eta_ticks"),
                "wind_shear_ms": w.get("wind_shear_ms"), "lightning_risk": w.get("lightning_risk"),
                "go": clearance == "clear"}

    # -------------------------------------------------------------- plan
    @staticmethod
    def _find_blueprint(blueprints: dict, ref: str) -> tuple[Optional[str], Optional[dict]]:
        if ref in blueprints and isinstance(blueprints[ref], dict):
            return ref, blueprints[ref]
        low = ref.strip().lower()
        for bid, bp in blueprints.items():
            if isinstance(bp, dict) and str(bp.get("name", "")).strip().lower() == low:
                return bid, bp
        return None, None

    @staticmethod
    def _is_launcher(bp: Optional[dict]) -> bool:
        return isinstance(bp, dict) and any((_num(s.get("propellant_mass_t")) or 0) > 0
                                            for s in bp.get("stages") or [] if isinstance(s, dict))

    def _assemblies(self, snap: dict) -> dict[str, dict]:
        """Snapshot assemblies overlaid with the (fresher) pulse position fields."""
        asms: dict[str, dict] = {}
        for aid, a in (snap.get("assemblies") or {}).items():
            if isinstance(a, dict):
                asms[str(a.get("assembly_id") or a.get("id") or aid)] = dict(a, _in_snapshot=True)
        try:
            latest = self.state.asset_latest()
        except Exception:
            latest = {}
        for aid, p in latest.items():
            cur = asms.setdefault(aid, {"assembly_id": aid, "_in_snapshot": False})
            for k in ("node_id", "in_transit", "label"):
                if p.get(k) is not None:
                    cur[k] = p[k]
        return asms

    def home_spaceport(self) -> str:
        """Our home spaceport: stream hello, then pulse, then compact snapshot; Vandenberg only as last resort."""
        try:
            hello = self.state.store.get_meta("hello") or {}
            if hello.get("home_spaceport_id"):
                return hello["home_spaceport_id"]
        except Exception:
            pass
        pulse = self.state.pulse() or {}
        snap = self.state.cached_snapshot() or {}
        return (pulse.get("home_spaceport_id") or snap.get("home_spaceport_id")
                or (snap.get("home_spaceport") or {}).get("id") or "earth_vandenberg")

    def plan(self, destination: str, kits: list[str], vehicle_assembly_id: str | None = None,
             vehicle_blueprint: str | None = None, spaceport: str | None = None,
             residual_fuel_t: float | None = None) -> LaunchPlan:
        """``residual_fuel_t``: propellant expected to remain after the ascent (e.g. from the test stand);
        when given, an onward leg that needs more is a problem rather than a note."""
        problems: list[str] = []
        notes: list[str] = []
        actions: list[dict] = []
        prerequisites: list[dict] = []
        est_cost = 0.0
        spaceport = spaceport or self.home_spaceport()

        try:
            catalog = self.state.catalog() or {}
        except Exception as e:
            catalog = {}
            problems.append(f"catalog unavailable ({type(e).__name__}: {e})")
        snap = self._snapshot()
        blueprints = snap.get("blueprints") or {}
        sp = next((s for s in catalog.get("earth_spaceports") or [] if s.get("id") == spaceport), None)
        if sp is None and (snap.get("home_spaceport") or {}).get("id") == spaceport:
            sp = snap["home_spaceport"]

        # ---- kits
        stowed = self.kits()
        chosen: list[dict] = []
        for ref in kits or []:
            if not isinstance(ref, str):
                problems.append(f"kit reference {ref!r} is not a string")
                continue
            k = stowed.get(ref)
            if k is None:
                problems.append(f"unknown kit {ref!r} (not a stowed kit in the receipts: never packed, already "
                                f"deployed or launched)")
                continue
            if any(c["id"] == k["id"] for c in chosen):
                continue
            if k.get("node") != spaceport:
                problems.append(f"kit {k['id']} ({k['label']}) is at {k.get('node')}, not at {spaceport}")
            chosen.append(k)
        payload = round(sum(float(k["mass_t"]) for k in chosen), 2)
        if not kits:
            notes.append("no kits: this launches the bare vehicle")

        # ---- vehicle
        asms = self._assemblies(snap)
        vehicle_ref: Optional[str] = None
        asm: Optional[dict] = None
        bp_id: Optional[str] = None
        bp: Optional[dict] = None
        build = False

        def idle_here(a: dict) -> bool:
            return a.get("node_id") == spaceport and not a.get("in_transit")

        if vehicle_assembly_id:
            asm = asms.get(vehicle_assembly_id) or next(
                (a for a in asms.values() if a.get("label") == vehicle_assembly_id), None)
            if asm is None:
                problems.append(f"unknown vehicle assembly {vehicle_assembly_id!r}")
            else:
                vehicle_ref = str(asm.get("assembly_id"))
                if not idle_here(asm):
                    problems.append(f"vehicle {vehicle_ref} is at {asm.get('node_id')}"
                                    f"{' (in transit)' if asm.get('in_transit') else ''}, not idle at {spaceport}")
                bp_id = asm.get("blueprint_id")
                bp = blueprints.get(bp_id) if bp_id else None
                if bp is None and vehicle_blueprint:
                    bp_id, bp = self._find_blueprint(blueprints, vehicle_blueprint)
        elif vehicle_blueprint:
            bp_id, bp = self._find_blueprint(blueprints, vehicle_blueprint)
            if bp is None:
                problems.append(f"unknown blueprint {vehicle_blueprint!r}")
            else:
                asm = next((a for a in asms.values() if a.get("blueprint_id") == bp_id and idle_here(a)), None)
                if asm is not None:
                    vehicle_ref = str(asm.get("assembly_id"))
                    notes.append(f"using idle {bp.get('name', bp_id)} {vehicle_ref} already at {spaceport}")
                else:
                    build = True
        else:
            pad = []
            for a in asms.values():
                b = blueprints.get(a.get("blueprint_id"))
                if idle_here(a) and self._is_launcher(b):
                    pad.append((a, b))
            fits = [x for x in pad if (_num(x[1].get("cargo_capacity_t")) or 0) >= payload]
            pick = min(fits, key=lambda x: (_num(x[1].get("cargo_capacity_t")) or 0)) if fits else (
                max(pad, key=lambda x: (_num(x[1].get("cargo_capacity_t")) or 0)) if pad else None)
            if pick is None:
                problems.append(f"no launch vehicle idle at {spaceport}; pass vehicle_blueprint to build one or "
                                f"vehicle_assembly_id")
            else:
                asm, bp = pick
                bp_id = asm.get("blueprint_id")
                vehicle_ref = str(asm.get("assembly_id"))
                notes.append(f"picked {bp.get('name', bp_id)} {vehicle_ref} idle at {spaceport}")

        if build and bp is not None:
            if not self._is_launcher(bp):
                problems.append(f"blueprint {bp.get('name', bp_id)} has no propellant stages: not a launch vehicle")
            tick = self.state.tick()
            vehicle_ref = f"lv-{_slug(str(bp.get('name') or bp_id))}-t{tick if tick is not None else 0}"
            actions.append({"kind": "build_assembly", "blueprint_id": bp_id, "node_id": spaceport, "packed": False,
                            "label": vehicle_ref})
            mult = _num((sp or {}).get("manufacturing_cost_mult")) or 1.0
            cost = (_num(bp.get("import_cost")) or 0.0) * mult
            est_cost += cost
            notes.append(f"builds a new {bp.get('name', bp_id)} labelled {vehicle_ref!r} (~${cost:,.0f}); the "
                         f"refuel/launch reference that label — if the server wants the asm-* id, re-plan with "
                         f"vehicle_assembly_id after the build receipt")
        elif asm is not None and bp is None and vehicle_ref:
            problems.append(f"vehicle {vehicle_ref} blueprint {asm.get('blueprint_id')!r} unknown: cannot check "
                            f"cargo or propellant (pass vehicle_blueprint)")
        elif asm is not None and bp is not None and not self._is_launcher(bp):
            problems.append(f"vehicle {vehicle_ref} ({bp.get('name', bp_id)}) has no propellant stages: "
                            f"not a launch vehicle")

        # ---- flight software (no hidden autopilot: an unbound vehicle cannot fly the ascent)
        self._check_flight_software(snap, asm if not build else None, vehicle_ref, bp, build, problems, notes,
                                    prerequisites)

        # ---- cargo
        if bp is not None:
            cap = _num(bp.get("cargo_capacity_t"))
            if cap is not None and payload > cap + 1e-9:
                problems.append(f"overweight: kits total {payload:g} t > {bp.get('name', bp_id)} cargo capacity "
                                f"{cap:g} t")

        # ---- propellant
        if vehicle_ref and bp is not None and self._is_launcher(bp):
            try:
                need = propellant_requirements(bp)
                exact = propellant_requirements(bp, margin=1.0)
            except (KeyError, TypeError, ValueError) as e:
                need, exact = {}, {}
                problems.append(f"cannot compute propellant for {bp.get('name', bp_id)}: {e!r}")
            if not build and asm is not None and not asm.get("_in_snapshot"):
                notes.append(f"onboard propellant of {vehicle_ref} unknown (not in snapshot): assumed empty")
            onboard_src = asm if (asm is not None and not build) else {}
            inv = ((snap.get("inventories") or {}).get(spaceport) or {})
            prices = catalog.get("spot_prices_earth") or {}
            loads: dict[str, float] = {}
            for com, req in need.items():
                onboard = _num(onboard_src.get(f"fuel_{com}_t")) or 0.0
                load = round(max(0.0, exact.get(com, req) - onboard), 2)
                if load < 0.05:
                    continue
                loads[f"{com}_tonnes"] = load
                stock = max(0.0, _num(inv.get(com)) or 0.0)
                deficit = req - onboard - stock
                if deficit <= 0.05:
                    continue
                total = math.ceil(deficit * 100 - 1e-6) / 100
                price = _num(prices.get(com))
                if price is None:
                    notes.append(f"no Earth spot price for {com}: its cost is not in est_cost")
                for q in _split(total):
                    actions.append({"kind": "spot_trade", "node_id": spaceport, "commodity": com, "delta_tonnes": q})
                    est_cost += (price or 0.0) * q
            if loads:
                actions.append(dict({"kind": "refuel_assembly", "assembly_id": vehicle_ref}, **loads))

        # ---- azimuth (and parking-orbit staging for destinations above low Earth orbit)
        azimuth: Optional[float] = None
        node = next((n for n in catalog.get("nodes") or [] if n.get("id") == destination), None)
        launch_node = destination
        onward: Optional[dict] = None
        if sp is None:
            problems.append(f"spaceport {spaceport!r} not in catalog earth_spaceports: cannot solve azimuth")
        elif destination not in EARTH_SHELLS and node is None:
            problems.append(f"unknown destination {destination!r}")
        elif not is_low_parking(catalog, destination):
            launch_node, azimuth, onward = self._stage_via_parking(sp, destination, catalog, bp, payload, chosen,
                                                                   vehicle_ref, residual_fuel_t, problems, notes)
        else:
            try:
                kw: dict = {}
                oe = (node or {}).get("orbital_elements") or {}
                if destination not in EARTH_SHELLS:
                    if oe.get("parent") == "earth" and _num(oe.get("a")) and _num(oe.get("inc_deg")) is not None:
                        kw = {"target_inc_deg": _num(oe["inc_deg"]),
                              "alt_km": max(0.0, (_num(oe["a"]) or 0.0) - EARTH_RADIUS_KM)}
                    else:
                        notes.append(f"{destination} is not an Earth orbit: azimuth solved for a default 400 km "
                                     f"51.64° LEO; check a direct launch there is possible")
                sol = solve_azimuth(sp, destination, **kw)
                azimuth = float(sol.launch_azimuth_deg)
                msg = (f"azimuth {azimuth:.2f}° -> inclination {sol.achieved_inc_deg:.2f}° "
                       f"(target {sol.target_inc_deg:.2f}°)")
                if not sol.feasible_direct:
                    msg += f", plane change {sol.plane_change_dv_ms:.0f} m/s needed"
                notes.append(msg)
            except Exception as e:
                problems.append(f"azimuth solve failed for {spaceport} -> {destination}: {type(e).__name__}: {e}")

        if vehicle_ref and azimuth is not None:
            actions.append({"kind": "launch_transit", "assembly_id": vehicle_ref, "destination_node": launch_node,
                            "launch_azimuth_deg": azimuth, "kits": [k["id"] for k in chosen],
                            "weather_override": False})
        followups = [onward] if onward else []
        followups += [dict({"kind": "deploy_kit", "kit_id": k["id"]}, **({"label": k["label"]} if k["label"] else {}))
                      for k in chosen]

        # ---- weather, debris, history, cash
        try:
            weather = self.window()
        except Exception as e:
            weather = {"error": f"{type(e).__name__}: {e}", "go": False}
        if weather.get("spaceport") and weather["spaceport"] != spaceport:
            notes.append(f"weather is only known for home spaceport {weather['spaceport']}, not {spaceport}")
        elif not weather.get("go"):
            shear = _num(weather.get("wind_shear_ms"))
            notes.append(f"weather not clear at {spaceport}: clearance={weather.get('clearance')}, wind shear "
                         f"{f'{shear:.1f}' if shear is not None else '?'} m/s, next clear in "
                         f"{weather.get('next_clear_eta_ticks')} ticks — hold, do not override")
        risk = _num((node or {}).get("collision_risk_pct"))
        if risk is not None and risk > DEBRIS_RISK_PCT:
            notes.append(f"debris risk: {risk:.0f}% collision risk at {destination} "
                         f"({_num(node.get('orbital_debris_t')) or 0:.1f} t debris)")
        try:
            h = self.history()["by_destination"].get(destination)
            if h:
                cpt = f", ${h['avg_cost_per_t']:,.0f}/t" if h.get("avg_cost_per_t") is not None else ""
                rate = f" ({h['success_rate']:.0%})" if h.get("success_rate") is not None else ""
                notes.append(f"history at {destination}: {h['launches']} launches, {h['successes']} reached "
                             f"orbit{rate}, {h['payload_t']:g} t delivered{cpt}")
            else:
                notes.append(f"history at {destination}: no launches recorded")
        except Exception as e:
            notes.append(f"history unavailable: {type(e).__name__}: {e}")
        try:
            cash = self.state.cash()
        except Exception:
            cash = None
        if cash is not None and est_cost > cash:
            problems.append(f"estimated cost ${est_cost:,.0f} exceeds cash ${cash:,.0f}")

        return LaunchPlan(ok=not problems, problems=problems, actions=actions, followups=followups,
                          est_cost=round(est_cost, 2), payload_t=payload, vehicle=vehicle_ref or "",
                          destination=destination, azimuth_deg=azimuth, weather=weather, notes=notes,
                          prerequisites=prerequisites, launch_node=launch_node)

    # ------------------------------------------------------- plan helpers
    @staticmethod
    def _check_flight_software(snap: dict, asm: Optional[dict], vehicle_ref: Optional[str], bp: Optional[dict],
                               build: bool, problems: list, notes: list, prerequisites: list) -> None:
        """Ascent program must be bound before launch_transit (bind_flight_software is Engineering's)."""
        progs = snap.get("flight_software")
        ascent = []
        if isinstance(progs, dict):
            ascent = [dict(p, id=p.get("id") or pid) for pid, p in progs.items()
                      if isinstance(p, dict) and p.get("phase") == "ascent"]
        elif isinstance(progs, list):
            ascent = [p for p in progs if isinstance(p, dict) and p.get("phase") == "ascent"]
        ascent.sort(key=lambda p: (_num(p.get("created_tick")) or 0, str(p.get("id"))))
        newest = ascent[-1] if ascent else None
        if not vehicle_ref:
            return
        bound = None
        known = False
        if asm is not None and isinstance(asm.get("flight_programs"), dict):
            known = True
            bound = asm["flight_programs"].get("ascent")
        elif build and progs is not None:
            known = True  # a freshly built vehicle has nothing bound
        if not known:
            notes.append(f"cannot see whether {vehicle_ref} has an ascent program bound: check "
                         f"assemblies.{vehicle_ref}.flight_programs before launch (there is no autopilot)")
        elif not bound:
            if newest:
                bind = {"kind": "bind_flight_software", "assembly_id": vehicle_ref, "phase": "ascent",
                        "program_id": newest.get("id")}
                prerequisites.append(bind)
                problems.append(f"no ascent flight software bound to {vehicle_ref}: Engineering must first send "
                                f"{json.dumps(bind)} ({newest.get('name')}, newest ascent program — use the one that "
                                f"passed the test stand) and the receipt must confirm before launch_transit"
                                + ("; the vehicle is built by this batch, so send the build first, then bind, "
                                   "then re-plan" if build else ""))
            else:
                problems.append(f"no ascent flight software bound to {vehicle_ref} and none uploaded: Engineering "
                                f"must upload_flight_software (phase ascent), qualify it and bind it")
        stages = [s for s in (bp or {}).get("stages") or [] if isinstance(s, dict)]
        if known and stages and stages[0].get("reusable") and len(stages) > 1:
            landing = (asm or {}).get("flight_programs", {}).get("booster_landing") if asm else None
            if not landing:
                notes.append(f"Stage 1 of {vehicle_ref} is reusable but no booster_landing program is bound: the "
                             f"booster will be expended (no recovered core, no -62% Stage-1 discount next build)")

    def _stage_via_parking(self, sp: dict, destination: str, catalog: dict, bp: Optional[dict], payload: float,
                           chosen: list[dict], vehicle_ref: Optional[str], residual_fuel_t: Optional[float],
                           problems: list, notes: list) -> tuple[str, Optional[float], Optional[dict]]:
        """Surface launches stop in a low parking shell; return (parking node, azimuth, onward action)."""
        try:
            pick = choose_parking(sp, destination, catalog)
        except Exception as e:
            pick = None
            problems.append(f"parking-orbit selection failed for {destination}: {type(e).__name__}: {e}")
        if not pick:
            if not any("parking" in p for p in problems):
                problems.append(f"no low parking shell reachable from {sp.get('id')} for {destination}")
            return destination, None, None
        parking, sol = pick["parking"], pick["azimuth"]
        azimuth = float(sol.launch_azimuth_deg)
        notes.append(f"{destination} is above low Earth orbit: the server rejects direct surface launches there, "
                     f"so this batch launches to parking shell {parking} (azimuth {azimuth:.2f}° -> inclination "
                     f"{sol.achieved_inc_deg:.2f}°, target {sol.target_inc_deg:.2f}°"
                     + (f", plane change {sol.plane_change_dv_ms:.0f} m/s" if not sol.feasible_direct else "")
                     + f"); followups[0] is the onward launch_transit {parking} -> {destination} to send after the "
                       f"'arrived at {parking}' event (re-run plan_transfer for tof_hours at departure)")
        onward = None
        tof = onward_tof_hours(catalog, parking, destination)
        dv = onward_dv_ms(catalog, parking, destination)
        if vehicle_ref:
            onward = {"kind": "launch_transit", "assembly_id": vehicle_ref, "destination_node": destination,
                      "kits": [k["id"] for k in chosen]}
            if tof is not None:
                onward["tof_hours"] = tof
            else:
                notes.append(f"onward leg {parking} -> {destination} is not Earth-orbit to Earth-orbit: set "
                             f"tof_hours from plan_transfer before sending followups[0]")
        if dv is not None:
            budget = onward_leg_budget(bp, payload, dv, residual_fuel_t)
            if budget is None:
                notes.append(f"onward leg {parking} -> {destination} needs {dv:.0f} m/s; vehicle mass/Isp unknown, "
                             f"propellant not checked")
            else:
                msg = (f"onward leg {parking} -> {destination}: {dv:.0f} m/s needs {budget['prop_needed_t']:.1f} t "
                       f"propellant left after the ascent (server rule (dry {budget['dry_after_ascent_t']:.1f} t + "
                       f"payload {payload:g} t) x (exp(dv/(Isp g0)) - 1), Isp {budget['isp_s']:.0f} s)")
                if budget["prop_needed_t"] > budget["upper_stage_capacity_t"] + 1e-6:
                    problems.append(msg + f" > upper-stage capacity {budget['upper_stage_capacity_t']:.1f} t: "
                                          f"impossible without an in-orbit top-up")
                elif budget["feasible"] is False:
                    problems.append(msg + f", but only {budget['residual_fuel_t']:.1f} t is expected to remain: "
                                          f"short {budget['shortfall_t']:.1f} t (top up at {parking} with "
                                          f"transfer_propellant/refuel_assembly, or stage the upper stage early)")
                else:
                    notes.append(msg + ("" if budget["feasible"] else
                                        "; pass residual_fuel_t (propellant left in the ascent test stand) to "
                                        "check it"))
        for k in chosen:
            kbp = self._kit_blueprint(k)
            if kbp is not None and not has_propulsion(kbp):
                notes.append(f"WARNING: kit {k['id']} ({k.get('blueprint')}) has no propulsion. Do NOT deploy it at "
                             f"{parking}: once unpacked it can never reach {destination}. Keep it stowed and fly it "
                             f"with followups[0] (kits riding an orbital leg is not yet proven on this server)")
            elif kbp is None:
                notes.append(f"kit {k['id']} blueprint {k.get('blueprint')!r} unknown: if it has no engine, do not "
                             f"deploy it at {parking}")
        return parking, azimuth, onward

    def _kit_blueprint(self, kit: dict) -> Optional[dict]:
        snap = self.state.cached_snapshot() or {}
        bps = snap.get("blueprints") or {}
        ref = str(kit.get("blueprint") or "")
        if ref in bps and isinstance(bps[ref], dict):
            return bps[ref]
        return self._find_blueprint(bps, ref)[1] if ref else None


def launch_tools(planner: LaunchPlanner) -> list[ToolSpec]:
    S = {"type": "string"}

    def opt_str(a: dict, key: str) -> Optional[str]:
        v = a.get(key)
        if v in (None, ""):
            return None
        if not isinstance(v, str):
            raise ValueError(f"{key} must be a string")
        return v

    def plan_launch(a: dict) -> Any:
        dest = a.get("destination")
        if not isinstance(dest, str) or not dest:
            raise ValueError("destination (node id string) is required")
        kits = a.get("kits", [])
        if kits is None:
            kits = []
        if not isinstance(kits, list) or not all(isinstance(k, str) for k in kits):
            raise ValueError("kits must be a list of kit ids or labels")
        return planner.plan(dest, kits, vehicle_assembly_id=opt_str(a, "vehicle_assembly_id"),
                            vehicle_blueprint=opt_str(a, "vehicle_blueprint"),
                            spaceport=opt_str(a, "spaceport") or None,
                            residual_fuel_t=_num(a.get("residual_fuel_t"))).to_dict()

    specs = [
        ("plan_launch", "Build (never send) a checked, ordered launch batch: optional build_assembly, propellant "
         "spot_trade buys (<=500 t each), refuel_assembly, launch_transit with solved azimuth and "
         "weather_override=false; plus followups for after arrival (for destinations above LEO: first the onward "
         "launch_transit parking->destination with tof_hours, then deploy_kit), prerequisites other departments "
         "must send first (Engineering's bind_flight_software), est_cost, weather, notes and the problems to fix "
         "first (ok=false while any remain). Surface launches only reach a low parking shell (launch_node). "
         "Vehicle: vehicle_assembly_id (id or label), else an idle vehicle of vehicle_blueprint on the pad, else "
         "builds one. residual_fuel_t: propellant expected to remain after the ascent (test stand) to check the "
         "onward leg.",
         _schema({"destination": S, "kits": {"type": "array", "items": S}, "vehicle_assembly_id": S,
                  "vehicle_blueprint": S, "spaceport": S, "residual_fuel_t": {"type": "number"}},
                 ["destination", "kits"]), plan_launch),
        ("launch_history", "Measured launch record from receipts: launches, successes, scrubs, success_rate, "
         "avg_cost_per_t (vehicle build + propellant since the previous launch, per delivered tonne), per "
         "destination, and the recent launches.", _schema(), lambda a: planner.history()),
        ("launch_window", "Home spaceport weather now: clearance, next_clear_eta_ticks, wind_shear_ms and go "
         "(true only when clear).", _schema(), lambda a: planner.window()),
    ]
    return [ToolSpec(name, desc, schema, _wrap(fn)) for name, desc, schema, fn in specs]
