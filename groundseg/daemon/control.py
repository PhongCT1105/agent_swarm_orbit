"""Deterministic fast-loop control daemon (/docs/actions).

Reads the ingestor's database every second and drives missions as explicit
state machines.  Rules:
  * every POST /v1/company/actions carries a deterministic idempotency_key that is
    recorded in the ``outbox`` first; HTTP 200 only means *queued*;
  * decisions are taken against a reconciled state snapshot (compact telemetry,
    kept within the free 2-per-16-ticks quota) plus the live stream, and a step
    is never re-issued until a newer snapshot shows it did not take effect;
  * DRY-RUN by default: actions are written to the outbox as ``dry_run`` and not
    sent.  Pass live=True (CLI ``--live``) to dispatch.
  * metered HITL stands are never called from the daemon.
"""
from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from ..astro.launch import solve_azimuth
from ..client import ApiError, SpaceRaceClient
from ..config import Config, redact
from ..db import Store

log = logging.getLogger("groundseg.daemon")
SW_DIR = Path(__file__).resolve().parent.parent / "flightsw"
LOX_FRAC = {"kerolox": 0.72, "methalox": 0.78, "hydrolox": 0.857, "lh2_ntp": 0.0, "xenon_hall": 0.0}
FUEL_OF = {"kerolox": "rp1", "methalox": "lch4", "hydrolox": "lh2", "lh2_ntp": "lh2", "xenon_hall": "xenon"}
SNAPSHOT_EVERY_TICKS = 9  # 2 free compact pulls / 16 ticks -> stay under with margin


def propellant_requirements(blueprint: dict, margin: float = 1.01) -> Dict[str, float]:
    need: Dict[str, float] = {}
    for s in blueprint.get("stages") or []:
        m = float(s["propellant_mass_t"]) * margin
        lf = LOX_FRAC[s["propellant"]]
        if lf:
            need["lox"] = need.get("lox", 0.0) + m * lf
        fuel = FUEL_OF[s["propellant"]]
        need[fuel] = need.get(fuel, 0.0) + m * (1.0 - lf)
    return {k: round(v, 2) for k, v in need.items()}


def source_hash(src: str) -> str:
    return hashlib.sha256(src.encode()).hexdigest()[:10]


@dataclass
class FirstOrbitMission:
    """Fuel, load software, wait for clear weather, launch the starter lifter to LEO."""
    assembly_id: str = "asm_starter_lifter_1"
    destination: str = "leo_return"
    programs: Dict[str, str] = field(default_factory=lambda: {"ascent": "ascent.py", "booster_landing": "booster_landing.py"})
    status: str = "init"
    note: str = ""

    def program_sources(self) -> Dict[str, str]:
        return {ph: (SW_DIR / fn).read_text() for ph, fn in self.programs.items()}

    def plan(self, snap: dict, pulse: Optional[dict], catalog: Optional[dict]) -> List[tuple]:
        """Return [(intent, idempotency_key_suffix, [actions])] for the current state."""
        asm = (snap.get("assemblies") or {}).get(self.assembly_id)
        if not asm:
            self.status, self.note = "done_or_missing", "assembly not on the ground/visible"
            return []
        if asm.get("in_transit") or not str(asm.get("node_id", "")).startswith("earth_"):
            self.status, self.note = "launched", f"assembly at {asm.get('node_id')} in_transit={asm.get('in_transit')}"
            return []
        tick = snap.get("tick")
        out: List[tuple] = []
        # 1) flight software: upload (named by content hash) and bind
        known = snap.get("flight_software") or {}
        names = {}
        if isinstance(known, dict):
            for pid, p in known.items():
                names[(p or {}).get("name", pid)] = pid
        elif isinstance(known, list):
            for p in known:
                names[p.get("name")] = p.get("id") or p.get("program_id")
        bound = asm.get("flight_programs") or {}
        for phase, src in self.program_sources().items():
            name = f"{phase}-{source_hash(src)}"
            if name not in names:
                out.append((f"upload {name}", f"upload-{name}",
                            [{"kind": "upload_flight_software", "name": name, "phase": phase, "source": src}]))
            elif bound.get(phase) not in (names[name], name):
                out.append((f"bind {name}", f"bind-{self.assembly_id}-{name}",
                            [{"kind": "bind_flight_software", "assembly_id": self.assembly_id, "phase": phase,
                              "program_id": names[name]}]))
        # 2) propellant
        bp = (snap.get("blueprints") or {}).get(asm.get("blueprint_id"), {})
        need = propellant_requirements(bp)
        node = asm["node_id"]
        inv = ((snap.get("inventories") or {}).get(node) or {}) if isinstance(snap.get("inventories"), dict) else {}
        buys, loads = [], {}
        for com, req in need.items():
            have = float(asm.get(f"fuel_{com}_t") or 0.0)
            if have >= req - 0.5:
                continue
            stock = float(inv.get(com) or 0.0)
            deficit = req - have - stock
            if deficit > 0.5:
                left = deficit
                while left > 0.01:
                    q = round(min(500.0, left), 2)
                    buys.append({"kind": "spot_trade", "node_id": node, "commodity": com, "delta_tonnes": q})
                    left -= q
            elif stock > 0.0:
                loads[f"{com}_tonnes"] = round(min(stock, req - have), 2)
        if buys:
            out.append(("buy propellant", f"buy-{self.assembly_id}-s{tick}", buys))
        elif loads:
            out.append(("refuel", f"refuel-{self.assembly_id}-s{tick}",
                        [dict({"kind": "refuel_assembly", "assembly_id": self.assembly_id}, **loads)]))
        if out:
            self.status, self.note = "preparing", "; ".join(i for i, _, _ in out)
            return out
        # 3) weather gate + launch
        weather = (pulse or {}).get("home_weather") or {}
        if weather.get("clearance") != "clear":
            self.status = "holding_weather"
            self.note = f"clearance={weather.get('clearance')} eta={weather.get('next_clear_eta_ticks')}"
            return []
        sp = next((s for s in (catalog or {}).get("earth_spaceports", []) if s["id"] == node), None)
        if not sp:
            self.status, self.note = "blocked", f"spaceport {node} not in catalog"
            return []
        az = solve_azimuth(sp, self.destination)
        self.status, self.note = "launching", f"az={az.launch_azimuth_deg} inc={az.achieved_inc_deg:.2f}"
        return [(f"launch {self.assembly_id} -> {self.destination}", f"launch-{self.assembly_id}-{self.destination}-s{tick}",
                 [{"kind": "launch_transit", "assembly_id": self.assembly_id, "destination_node": self.destination,
                   "launch_azimuth_deg": az.launch_azimuth_deg, "weather_override": False}])]


class ControlDaemon:
    def __init__(self, cfg: Config, store: Store, live: bool = False, client: Optional[SpaceRaceClient] = None,
                 missions: Optional[list] = None):
        self.cfg, self.store, self.live = cfg, store, live
        self.client = client or SpaceRaceClient(cfg)
        self.missions = missions if missions is not None else [FirstOrbitMission()]
        self.company = None
        self.catalog: Optional[dict] = None

    def _snapshot(self, tick: Optional[int]) -> Optional[dict]:
        last = self.store.latest_snapshot("state_snapshots", "telemetry_compact")
        if last and tick is not None and last["tick"] is not None and tick - last["tick"] < SNAPSHOT_EVERY_TICKS:
            return last["data"]
        try:
            snap = self.client.telemetry_compact()
        except ApiError as e:
            log.error("snapshot failed: %s", e)
            return last["data"] if last else None
        self.store.snapshot("state_snapshots", snap.get("tick"), "telemetry_compact", snap)
        if snap.get("dsn_downlink_fee_charged"):
            log.warning("DSN fee charged on snapshot: %s", snap.get("dsn_downlink_fee_charged"))
        return snap

    def dispatch(self, intent: str, key: str, actions: list, tick: Optional[int]) -> None:
        key = f"{self.company or 'co'}-{key}"[:120]
        if self.store.outbox_get(key):
            return  # already dispatched (or dry-run logged) - deterministic dedup
        self.store.outbox_put(key, tick, intent, actions, "pending" if self.live else "dry_run")
        if not self.live:
            log.info("[dry-run] %s key=%s actions=%s", intent, key, [a["kind"] for a in actions])
            return
        try:
            resp = self.client.actions(actions, idempotency_key=key)
            self.store.outbox_update(key, "queued", 200, resp)
            log.info("queued %s key=%s resp=%s", intent, key, resp)
        except ApiError as e:
            self.store.outbox_update(key, "rejected", e.status, e.body)
            log.error("rejected %s: %s", intent, e)
        except Exception as e:  # ambiguous transport failure: idempotent key makes a later retry safe
            self.store.outbox_update(key, "ambiguous", None, redact(str(e), self.cfg.token))
            log.error("ambiguous dispatch %s: %s", intent, redact(str(e), self.cfg.token))

    def tick_once(self) -> dict:
        pulse = self.store.latest_pulse()
        tick = (pulse or {}).get("tick")
        if self.catalog is None:
            cat = self.store.latest_snapshot("state_snapshots", "catalog")
            if cat:
                self.catalog = cat["data"]
            else:
                self.catalog = self.client.catalog()
                self.store.snapshot("state_snapshots", self.catalog.get("tick"), "catalog", self.catalog)
        report = {"tick": tick, "live": self.live, "missions": []}
        active = [m for m in self.missions if m.status not in ("launched", "done_or_missing")]
        if not active:
            return report
        snap = self._snapshot(tick)
        if not snap:
            return report
        self.company = snap.get("company_id", self.company)
        for m in active:
            for intent, key, actions in m.plan(snap, pulse, self.catalog):
                self.dispatch(intent, key, actions, tick)
            report["missions"].append({"mission": type(m).__name__, "status": m.status, "note": m.note})
        self.store.set_meta("daemon_report", report)
        return report

    def run(self, period_s: float = 1.0, max_iters: Optional[int] = None) -> None:
        n = 0
        last_tick = None
        while max_iters is None or n < max_iters:
            n += 1
            pulse = self.store.latest_pulse()
            tick = (pulse or {}).get("tick")
            if tick != last_tick:
                try:
                    rep = self.tick_once()
                    log.info("tick %s: %s", tick, rep["missions"])
                except Exception:
                    log.exception("daemon tick failed")
                last_tick = tick
            time.sleep(period_s)
