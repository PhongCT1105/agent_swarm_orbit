"""Runs the organization against the live game: tick loop, reflexes, triggers, dispatch.

Dry-run by default: approved batches are written to the outbox as ``dry_run``.
``live=True`` posts them to POST /v1/company/actions with deterministic idempotency keys.
The kill switch file (data/STOP) stops all dispatch, reflexes included.
"""
from __future__ import annotations

import logging
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from ..client import ApiError, SpaceRaceClient
from ..config import ROOT, redact
from ..db import Store
from .costs import CostContext, estimate_batch_cost
from .gate import GateConfig, GateContext, PolicyGate
from .memory import AgentMemory
from .org import DEPARTMENTS, due_departments
from .schema import ActionSchema

log = logging.getLogger("groundseg.agent.runner")

TRIGGER_CATEGORIES = {"thermal_runaway", "impact", "subsystem_fault"}
CASH_TRIGGER_USD = 100_000.0
LOSING_PAIRS: Set[Tuple[str, str]] = {("SunSat-1", "sso_polar")}
_KIT_RE = re.compile(r"packed payload kit '([^']+)' \((kit-\d+), blueprint ([^,]+),")
_DEPLOY_RE = re.compile(r"deployed kit (kit-\d+) as '([^']+)' \((asm-\d+)\) at (\S+)")
_WATCH_RE = re.compile(r"^\s*([\w\-]+)(?:\.(\w+))?\s*(<=|>=|<|>|==)\s*(-?[\d.]+)\s*$")


MATCH_END = 10080
SPEND_WINDOW_TICKS = 240   # the "per-hour" cap is a rolling window of game ticks (~10 real minutes), not a real hour
KEY_NAMES = ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY")


def load_anthropic_key(env_path: Path = ROOT / ".env") -> None:
    """Export ANTHROPIC_API_KEY from the environment or .env (ANTHROPIC_API_KEY or CLAUDE_API_KEY).
    Never logs the value."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    if os.environ.get("CLAUDE_API_KEY"):
        os.environ["ANTHROPIC_API_KEY"] = os.environ["CLAUDE_API_KEY"]
        return
    if not env_path.exists():
        return
    found = {}
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        for name in KEY_NAMES:
            if line.startswith(name + "="):
                found[name] = line.split("=", 1)[1].strip().strip('"').strip("'")
    for name in KEY_NAMES:
        if found.get(name):
            os.environ["ANTHROPIC_API_KEY"] = found[name]
            return


def _trim_sell(a: dict) -> dict:
    """Selling the whole displayed stock fails on float rounding ("need 1.96t, have 1.96t"): trim 1 kg, round down."""
    if isinstance(a, dict) and a.get("kind") == "post_market_order" and a.get("side") == "sell":
        q = a.get("quantity")
        if isinstance(q, (int, float)) and q > 0.002:
            return dict(a, quantity=math.floor((float(q) - 0.001) * 1000) / 1000)
    return a


def _is_drain(a: dict) -> bool:
    return (isinstance(a, dict) and a.get("kind") == "refuel_assembly"
            and any(k.endswith("_tonnes") and isinstance(v, (int, float)) and v < 0 for k, v in a.items()))


def _clamp_drain(a: dict, assemblies: dict) -> dict:
    """A drain planned ticks ago goes stale as a faulted cryo tank boils off ("cannot offload more propellant
    than currently onboard"): cap each negative amount at exactly what is onboard now, so draining everything
    (needed before a repack) still empties the tank."""
    if not _is_drain(a):
        return a
    asm = assemblies.get(a.get("assembly_id")) if isinstance(assemblies, dict) else None
    if not isinstance(asm, dict):
        return a
    out = dict(a)
    for k, v in a.items():
        if k.endswith("_tonnes") and isinstance(v, (int, float)) and v < 0:
            name = k[: -len("_tonnes")]
            have = asm.get(f"fuel_{name}_t", asm.get("fuel_xenon_t") if name in ("xe", "xenon") else None)
            if isinstance(have, (int, float)):
                out[k] = -min(-v, max(0.0, float(have)))
    return out


class OutboxDispatcher:
    def __init__(self, store: Store, client: SpaceRaceClient, live: bool, company_id: str, stop_file: Path,
                 token: str = ""):
        self.store, self.client, self.live = store, client, live
        self.company_id, self.stop_file, self.token = company_id, stop_file, token

    def dispatch(self, cycle_id: str, batch_index: int, actions: List[dict], intent: str) -> dict:
        actions = [_trim_sell(a) for a in actions]
        if self.live and any(_is_drain(a) for a in actions):
            try:
                asms = (self.client.telemetry_compact() or {}).get("assemblies") or {}
                actions = [_clamp_drain(a, asms) for a in actions]
            except Exception:
                log.exception("drain clamp: telemetry read failed; sending as planned")
        key = f"{self.company_id}-{cycle_id}-b{batch_index}"[:120]
        if self.stop_file.exists():
            return {"status": "stopped", "idempotency_key": key, "response": None}
        if self.store.outbox_get(key):
            return {"status": "duplicate", "idempotency_key": key, "response": None}
        tick = (self.store.latest_pulse() or {}).get("tick")
        self.store.outbox_put(key, tick, intent, actions, "pending" if self.live else "dry_run")
        if not self.live:
            log.info("[dry-run] %s key=%s kinds=%s", intent[:80], key, [a.get("kind") for a in actions])
            return {"status": "dry_run", "idempotency_key": key, "response": None}
        try:
            resp = self.client.actions(actions, idempotency_key=key)
            self.store.outbox_update(key, "queued", 200, resp)
            return {"status": "queued", "idempotency_key": key, "response": resp}
        except ApiError as e:
            self.store.outbox_update(key, "rejected", e.status, e.body)
            return {"status": "rejected", "idempotency_key": key, "response": str(e.body)[:2000]}
        except Exception as e:  # ambiguous transport failure; the idempotency key makes a retry safe
            msg = redact(str(e), self.token)
            self.store.outbox_update(key, "ambiguous", None, msg)
            return {"status": "ambiguous", "idempotency_key": key, "response": msg}


def thermal_reflex(asset_latest: Dict[str, dict]) -> List[dict]:
    out = []
    for aid, a in sorted(asset_latest.items()):
        node = str(a.get("node_id") or "")
        temp = a.get("bus_temp_k")
        if node.startswith("earth_") or a.get("in_transit") or temp is None or (a.get("health") or 0) <= 0.05:
            continue
        if temp > 370:
            out.append({"kind": "set_policy", "assembly_id": aid, "duty_cycle": 0.0})
        elif temp > 340:
            out.append({"kind": "set_policy", "assembly_id": aid, "duty_cycle": 0.5})
    return out


def evaluate_watch(condition: str, state: Any) -> Optional[bool]:
    m = _WATCH_RE.match(condition or "")
    if not m:
        return None
    subject, field, op, num = m.group(1), m.group(2), m.group(3), float(m.group(4))
    if field is None:
        if subject != "cash":
            return None
        val = state.cash()
    else:
        val = (state.asset_latest().get(subject) or {}).get(field)
    if not isinstance(val, (int, float)):
        return None
    return {"<": val < num, ">": val > num, "<=": val <= num, ">=": val >= num, "==": val == num}[op]


class OrgRunner:
    def __init__(self, cfg: Any, store: Store, live: bool = False, client: Optional[SpaceRaceClient] = None,
                 org: Any = None, state: Any = None, memory: Optional[AgentMemory] = None,
                 gate_config: Optional[GateConfig] = None, anthropic_client: Any = None):
        self.cfg, self.store, self.live = cfg, store, live
        self.background_cycles = False   # run() turns this on: meetings never block reflexes/autopilot
        self.client = client or SpaceRaceClient(cfg)
        self.memory = memory or AgentMemory(store)
        self.memory.seed_default_lessons()
        if state is None:
            from .state import GameState
            state = GameState(store, self.client)
        self.state = state
        self.gate_config = gate_config or GateConfig()
        self.company_id = (self.store.get_meta("hello") or {}).get("company_id", "co")
        self.dispatcher = OutboxDispatcher(store, self.client, live, self.company_id, self.gate_config.stop_file,
                                           getattr(cfg, "token", ""))
        self.schema = ActionSchema.from_server(self.state.schema())
        from .limits import SpendingLimits
        self.limits = SpendingLimits(store, self.gate_config, self.state.cash, on_change=self._limits_changed)
        self.gate = PolicyGate(self.gate_config, self.schema, self._cost_context())
        self.company_label = self._company_label()
        self.signals = self.launch = self.safety = self.strategist = self.forecaster = self.learning = self.milestones = self.finance = self.missionops = None
        self.handoff = self.comms = self.repair = None
        self._load_extras()
        self.org = org or self._build_org(anthropic_client)
        try:
            from . import durable
            if durable.configured() and os.environ.get("DI_UNDERTAKING_ID"):
                self.org.durable_gate = durable.DurableGate(os.environ["DI_UNDERTAKING_ID"])
                log.info("every action batch is checked by Durable Intelligence rules")
        except Exception:
            log.exception("durable gate unavailable")
        try:
            from .lessonrules import check_actions
            self.org.precheck = lambda acts: check_actions(acts, self.state)
        except Exception:
            log.exception("lesson precheck unavailable")
        self.last_tick: Optional[int] = None
        self.last_run: Dict[str, int] = {}
        self.last_cash: Optional[float] = None
        self.seen_rfps: Set[str] = set()

    # -------------------------------------------------------------- optional capability modules
    def _company_label(self) -> str:
        try:
            w = self.client.whoami()
            return f"{w.get('name')} ({w.get('company_id')}, home spaceport {w.get('home_spaceport_id')})"
        except Exception:
            return f"our company ({self.company_id})"

    def _load_extras(self) -> None:
        """Signal detection, launch planning, safety layer, budget strategy. Each is optional:
        a module that fails to load is logged and skipped, never fatal."""
        try:
            from .signals import SignalDetector
            self.signals = SignalDetector(self.state, self.store)
        except Exception:
            log.exception("signals module unavailable")
        try:
            from .launch import LaunchPlanner
            self.launch = LaunchPlanner(self.state)
        except Exception:
            log.exception("launch module unavailable")
        try:
            from .safety import SafetyLayer
            self.safety = SafetyLayer(self.store, self.memory, self.state)
        except Exception:
            log.exception("safety module unavailable")
        try:
            from .missionops import MissionOps
            self.missionops = MissionOps(self.state)
        except Exception:
            log.exception("missionops module unavailable")
        try:
            from .handoff import Handoff
            self.handoff = Handoff(self.state)
        except Exception:
            log.exception("handoff module unavailable")
        try:
            from .comms import CommsDesk
            self.comms = CommsDesk(self.store, self.state)
        except Exception:
            log.exception("comms module unavailable")
        try:
            from .repair import RepairPlanner
            self.repair = RepairPlanner(self.state)
        except Exception:
            log.exception("repair module unavailable")
        try:
            from . import finance as _finance  # noqa: F401  (tools take the GameState)
            self.finance = self.state
        except Exception:
            log.exception("finance module unavailable")
        try:
            from .milestones import MilestoneTracker
            self.milestones = MilestoneTracker(self.store, self.state)
        except Exception:
            log.exception("milestones module unavailable")
        try:
            from .learning import LearningLoop
            self.learning = LearningLoop(self.store, self.memory, self.state)
        except Exception:
            log.exception("learning module unavailable")
        try:
            from .forecast import Forecaster
            self.forecaster = Forecaster(self.store, self.state)
        except Exception:
            log.exception("forecast module unavailable")
        try:
            from .strategy import BudgetStrategist
            self.strategist = BudgetStrategist(self.state, self.memory, self.store,
                                               reserve_floor=self.gate_config.reserve_floor)
        except Exception:
            log.exception("strategy module unavailable")

    def extra_tools(self) -> List[Any]:
        tools: List[Any] = []
        try:
            from .lessonrules import lessonrule_tools
            tools += lessonrule_tools(self)
        except Exception:
            log.exception("lessonrule tools unavailable")
        try:
            from .revenue import revenue_tools
            tools += revenue_tools(self)
        except Exception:
            log.exception("revenue tools unavailable")
        try:
            from .playbooks import playbook_tools
            tools += playbook_tools(self)
        except Exception:
            log.exception("playbook tools unavailable")
        try:
            from .review import review_tools
            tools += review_tools(self)
        except Exception:
            log.exception("review tools unavailable")
        try:
            from .supervisors import site_tools
            tools += site_tools(self.state, self.launch, self.signals)
        except Exception:
            log.exception("site_report tool unavailable")
        try:
            from .nemo_bridge import nemo_tools
            tools += nemo_tools(self)
        except Exception:
            log.exception("Nemo ground-segment tools unavailable")
        pairs = [("signals", "signal_tools", self.signals), ("launch", "launch_tools", self.launch),
                 ("safety", "safety_tools", self.safety), ("strategy", "strategy_tools", self.strategist),
                 ("forecast", "forecast_tools", self.forecaster), ("learning", "learning_tools", self.learning),
                 ("milestones", "milestone_tools", self.milestones), ("finance", "finance_tools", self.finance),
                 ("missionops", "missionops_tools", self.missionops), ("handoff", "handoff_tools", self.handoff),
                 ("comms", "comms_tools", self.comms), ("repair", "repair_tools", self.repair)]
        for mod, fn, obj in pairs:
            if obj is None:
                continue
            try:
                m = __import__(f"groundseg.agent.{mod}", fromlist=[fn])
                tools += getattr(m, fn)(obj)
            except Exception:
                log.exception("tools from %s unavailable", mod)
        return tools

    def digest(self) -> str:
        from .digest import build_digest
        parts = [build_digest(self.state, self.memory)]
        tick = self.state.tick()
        try:
            if self.strategist is not None:
                ph = self.strategist.phase(tick)
                parts.append(f"MATCH PHASE: {ph.name} ({ph.remaining_ticks} ticks left; approve only payback < "
                             f"{ph.max_payback_ticks} ticks). {ph.note}")
        except Exception:
            log.exception("phase failed")
        try:
            if self.milestones is not None:
                from .milestones import milestone_text
                mt = milestone_text(self.milestones)
                if mt:
                    parts.insert(1, mt)
        except Exception:
            log.exception("milestone text failed")
        try:
            tm = self._timing_text(tick)
            if tm:
                parts.insert(1, tm)
        except Exception:
            log.exception("timing text failed")
        try:
            ready = self._ready_launch()
            if ready:
                parts.append(ready)
        except Exception:
            log.exception("ready-launch check failed")
        try:
            if self.finance is not None:
                from .finance import nev_breakdown
                nb = nev_breakdown(self.state) or {}
                rep, mdl = nb.get("reported") or {}, nb.get("model") or {}
                if rep:
                    parts.append("NEV SPLIT (score formula): " + " | ".join(
                        f"{k} ${float(v):,.0f}" for k, v in rep.items() if isinstance(v, (int, float))) +
                        f" | residual ${float(nb.get('residual_vs_reported') or 0):,.0f} | wear erodes "
                        f"${float(mdl.get('appraisal_decay_per_tick') or 0):,.0f}/tick. Earth-built hardware = 0.8x NEV at "
                        "purchase; off-Earth unpowered infra 0.88x x health; launch propellant and expended stages are sunk.")
        except Exception:
            log.exception("nev split failed")
        try:
            from .lessonrules import escalation_text
            esc = escalation_text(self.store)
            if esc:
                parts.insert(1, esc)
        except Exception:
            log.exception("escalation line failed")
        try:
            from .playbooks import playbook_text
            pb = playbook_text(self.store)
            if pb:
                parts.insert(1, pb)
        except Exception:
            log.exception("playbook line failed")
        try:
            from .review import priorities_text
            pt = priorities_text(self.store)
            if pt:
                parts.insert(1, pt)
        except Exception:
            log.exception("priorities line failed")
        try:
            from .revenue import revenue_text
            rv = revenue_text(self.store, self.state)
            if rv:
                parts.append(rv)
        except Exception:
            log.exception("revenue line failed")
        try:
            m = self._money_text()
            if m:
                parts.append(m)
        except Exception:
            log.exception("money line failed")
        for mod, fn, obj in (("handoff", "handoff_text", self.handoff), ("comms", "comms_text", self.comms),
                             ("repair", "repair_text", self.repair)):
            if obj is None:
                continue
            try:
                txt = getattr(__import__(f"groundseg.agent.{mod}", fromlist=[fn]), fn)(obj)
                if txt:
                    parts.append(txt)
            except Exception:
                log.exception("%s digest line failed", mod)
        try:
            lim = self.limits.current()
            parts.append("SPENDING LIMITS (CEO-tunable within hard bounds): per-cycle cap ${:,.0f}; per-hour cap ${:,.0f}; "
                         "test-stand budget ${:,.0f}; reserve floor ${:,.0f}.".format(
                             lim["max_spend_per_cycle"], lim["max_spend_per_hour"], lim["test_budget"],
                             lim["reserve_floor"]))
        except Exception:
            log.exception("limits digest failed")
        try:
            if self.safety is not None:
                st = self.safety.status(tick)
                parts.append("SAFETY: " + ("CAPEX FROZEN until tick %s: %s" % (st.until_tick, "; ".join(st.reasons))
                                           if st.frozen else "normal"))
        except Exception:
            log.exception("safety status failed")
        try:
            if self.learning is not None:
                tr = self.learning.track_record_text()
                if tr:
                    parts.append("TRACK RECORD (graded past decisions; weigh proposals by department trust):\n" + tr)
        except Exception:
            log.exception("track record failed")
        try:
            if self.forecaster is not None:
                self.forecaster.update(tick)
                rows = self.forecaster.outlook(horizons=(200,), limit=8)
                if rows:
                    parts.append("FORECAST (200 ticks; self-tuning ensemble; f=[p10,p50,p90]; skill = accuracy gain over 'no change' "
                                 "(<=0 means no edge: treat p10-p90 as the risk band, not a prediction); get_forecast for more):\n" + "\n".join(
                        "- " + json.dumps(r, default=str)[:220] for r in rows))
        except Exception:
            log.exception("forecast digest failed")
        try:
            if self.signals is not None:
                sig = self.signals.recent(limit=12, min_severity="warning")
                if sig:
                    parts.append("SIGNALS (warning+):\n" + "\n".join(
                        f"- [{x.get('severity')}] {x.get('kind')} {x.get('subject')}: {x.get('message')}" for x in sig))
        except Exception:
            log.exception("signals digest failed")
        return "\n\n".join(parts)[:16000]

    def _timing_text(self, tick: Optional[int]) -> Optional[str]:
        """Real-world vs simulation clock, measured from the stream, so agents can price deliberation time."""
        import datetime as _dt
        rows = self.store.conn.execute(
            "SELECT tick, received_at FROM packets WHERE kind='telemetry_pulse' ORDER BY rowid DESC LIMIT 400").fetchall()
        if len(rows) < 2:
            return None
        (t1, r1), (t0, r0) = (rows[0]["tick"], rows[0]["received_at"]), (rows[-1]["tick"], rows[-1]["received_at"])
        if t1 <= t0 or r1 <= r0:
            return None
        spt = (r1 - r0) / (t1 - t0)                      # real seconds per tick
        tick = tick if tick is not None else t1
        now = _dt.datetime.now()
        hh, mm = (os.environ.get("GROUNDSEG_DEADLINE", "15:00").split(":") + ["0"])[:2]
        deadline = now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        mins_left = max(0.0, (deadline - now).total_seconds() / 60.0)
        ticks_to_deadline = int(mins_left * 60 / spt)
        cyc = self.store.conn.execute("SELECT tick, created_at FROM agent_cycles ORDER BY id DESC LIMIT 6").fetchall()
        cyc_txt = ""
        if len(cyc) >= 2:
            dt_ticks = (cyc[0]["tick"] - cyc[-1]["tick"]) / (len(cyc) - 1)
            dt_real = (cyc[0]["created_at"] - cyc[-1]["created_at"]) / (len(cyc) - 1)
            if dt_ticks > 0:
                cyc_txt = (f" Each organization cycle currently takes ~{dt_real:.0f} s real = ~{dt_ticks:.0f} ticks "
                           f"(~{dt_ticks * 8.64 / 24:.0f} sim days): a decision deferred one cycle costs that much time.")
        end_real = now + _dt.timedelta(seconds=max(0, MATCH_END - tick) * spt)
        return (f"TIMING: real time {now:%H:%M}; 1 tick = {spt:.1f} s real = 8.64 sim hours; {60 / spt:.0f} ticks per real "
                f"minute. Competition submission/judging at {deadline:%H:%M} = {mins_left:.0f} real minutes = ~{ticks_to_deadline} "
                f"ticks from now (tick ~{tick + ticks_to_deadline}); match end tick {MATCH_END} ≈ {end_real:%H:%M} real."
                f"{cyc_txt} Milestones must be reached before {deadline:%H:%M} to count for judging; a launch, transfer "
                "and deploy takes several cycles, so start it now.")

    def _ready_launch(self) -> Optional[str]:
        """Deterministic: a packed kit at the home pad + an idle healthy vehicle there = a milestone waiting."""
        if self.launch is None:
            return None
        home = self.launch.home_spaceport()
        kits = {k["id"]: k for k in self.launch.kits().values() if k.get("node") == home}
        vehicles = [a for a in (self.state.asset_latest() or {}).values()
                    if a.get("node_id") == home and not a.get("in_transit") and (a.get("health") or 0) > 0.5
                    and str(a.get("assembly_id", "")).startswith("asm-")]
        if not kits or not vehicles:
            return None
        w = self.launch.window()
        kit_s = ", ".join(f"{k['id']} ({k.get('label')}, {k.get('blueprint')}, {k.get('mass_t')} t)" for k in kits.values())
        veh_s = ", ".join(f"{v['assembly_id']} ({v.get('label')}, fuel {v.get('fuel_t')} t)" for v in vehicles)
        return (f"READY LAUNCH (milestone waiting): kits at {home}: {kit_s}; vehicles idle there: {veh_s}; weather "
                f"{'GO' if w.get('go') else 'HOLD'} ({w.get('clearance')}, next clear in {w.get('eta_ticks', w.get('next_clear_eta_ticks'))} ticks). "
                "Launch: plan_launch -> one proposal with the full chain; CEO: approve the same cycle unless a stand test "
                "failed or the gate rejects. SERVER RULE (receipt t3110): launch_transit cannot go from the surface "
                "straight to meo_ring/geo_ring; launch to a LOW PARKING ORBIT first (e.g. destination_node 'leo_return', "
                "azimuth solved for that node), then transfer onward in a later step once ORBIT ACHIEVED. First orbit is "
                "the milestone: get to leo_return now.")

    def _limits_changed(self, cur: dict) -> None:
        """Keep every component that caches the reserve floor in step with the gate config."""
        floor = cur.get("reserve_floor")
        org = getattr(self, "org", None)
        if org is not None and floor:
            org.reserve_floor = floor
        if getattr(self, "strategist", None) is not None and floor:
            self.strategist.reserve_floor = floor

    def _pre_cycle(self, tick: Optional[int]) -> None:
        if self.learning is not None:
            try:
                graded = self.learning.grade(tick)
                added = self.learning.mine_lessons(tick)
                if graded or added:
                    log.info("learning loop: graded %d decisions, added %d lessons", len(graded), len(added))
            except Exception:
                log.exception("learning loop failed")
        if self.strategist is not None:
            set_ = self.strategist.apply_if_unset(tick)
            if set_:
                log.info("strategist seeded budgets: %s", set_)

    # -------------------------------------------------------------- context builders
    def _cost_context(self) -> CostContext:
        try:  # hub prices, spaceport multipliers, insurance, ask premium (finance audit)
            return CostContext.from_catalog(self.state.catalog() or {}, self.state.snapshot() or {})
        except Exception:
            log.exception("CostContext.from_catalog failed; using basic cost context")
        cat = self.state.catalog() or {}
        prices = {k: float(v) for k, v in (cat.get("spot_prices_earth") or {}).items() if isinstance(v, (int, float))}
        bps: Dict[str, dict] = {}
        snap = self.state.snapshot() or {}
        for bid, bp in (snap.get("blueprints") or {}).items():
            bps[bid] = bp
            if bp.get("name"):
                bps[bp["name"]] = bp
        return CostContext(spot_prices=prices, blueprints=bps)

    def estimate_cost(self, actions: List[dict]) -> float:
        self.gate.costs = self._cost_context()
        return estimate_batch_cost(actions, self.gate.costs)

    def _kits_and_pairs(self) -> Tuple[Dict[str, str], Dict[Tuple[str, str], int]]:
        kit_bp: Dict[str, str] = {}
        asm_pair: Dict[str, Tuple[str, str]] = {}
        for r in self.state.receipts(0, limit=5000):
            s = r.get("summary") or ""
            m = _KIT_RE.search(s)
            if m:
                kit_bp[m.group(1)] = kit_bp[m.group(2)] = m.group(3).strip()
            m = _DEPLOY_RE.search(s)
            if m and m.group(1) in kit_bp:
                asm_pair[m.group(3)] = (kit_bp[m.group(1)], m.group(4))
        pairs: Dict[Tuple[str, str], int] = {}
        for asm, pair in asm_pair.items():
            pairs[pair] = pairs.get(pair, 0) + len(self.state.asset_series(asm, limit=10_000))
        return kit_bp, pairs

    def gate_context(self, cycle_spent: float) -> GateContext:
        kit_bp, pairs = self._kits_and_pairs()
        return GateContext(cash=self.state.cash(), cycle_spent=cycle_spent,
                           hour_spent=self.memory.spent_in_window(self.state.tick(), SPEND_WINDOW_TICKS,
                                                                  SPEND_WINDOW_TICKS * 2.5),
                           test_spent=self.memory.total_spent("test_stand"), kit_blueprints=kit_bp,
                           pair_history_ticks=pairs, losing_pairs=set(LOSING_PAIRS))

    def _test_stand(self, kind: str, body: dict) -> dict:
        if not self.live:
            return {"status": "dry_run", "note": "test stands only run in live mode"}
        fn = self.client.test_stand_flight if kind == "flight" else self.client.test_stand_autonomy
        return fn(body)

    def _build_org(self, anthropic_client: Any):
        from .swarm import Organization
        from .tools import build_read_tools
        if anthropic_client is None:
            import anthropic
            load_anthropic_key()
            from . import durable
            if os.environ.get("DI_PROXY") == "1" and durable.configured():
                anthropic_client = durable.durable_anthropic_client(os.environ.get("DI_UNDERTAKING_ID"))
                log.info("LLM calls go through the Durable Intelligence proxy")
            else:
                anthropic_client = anthropic.Anthropic()
        return Organization(
            client=anthropic_client, memory=self.memory, gate=self.gate, dispatcher=self.dispatcher,
            read_tools=build_read_tools(self.state, self.memory) + self.extra_tools(), gate_context=self.gate_context,
            estimate_cost=self.estimate_cost, digest_fn=self.digest,
            cash_fn=self.state.cash, test_stand=self._test_stand, reserve_floor=self.gate_config.reserve_floor,
            safety=self.safety, pre_cycle=self._pre_cycle, company=self.company_label, limits=self.limits)

    # -------------------------------------------------------------- loop
    def _triggers(self, tick: int) -> List[str]:
        reasons: List[str] = []
        since = self.last_tick if self.last_tick is not None else tick - 1
        for e in self.state.events(since + 1, limit=200):
            if e.get("category") in TRIGGER_CATEGORIES:
                reasons.append(f"alert:{e.get('category')}")
        for r in self.state.receipts(since + 1, limit=200):
            if r.get("ok") == 0:
                reasons.append("failed_receipt")
        c = self.store.conn
        if c.execute("SELECT COUNT(*) FROM order_fills WHERE tick>?", (since,)).fetchone()[0]:
            reasons.append("order_fill")
        if c.execute("SELECT COUNT(*) FROM dms WHERE tick>?", (since,)).fetchone()[0]:
            reasons.append("dm_received")
        rfps = (self.state.market("rfps") or {}).get("rfps") or []
        ids = {str(r.get("id")) for r in rfps if isinstance(r, dict)}
        if ids - self.seen_rfps and self.seen_rfps:
            reasons.append("new_rfp")
        self.seen_rfps |= ids
        if self.signals is not None:
            try:
                for sig in self.signals.scan(tick):
                    if sig.severity == "alert":
                        reasons.append(f"alert:signal:{sig.kind}")
            except Exception:
                log.exception("signal scan failed")
        cash = self.state.cash()
        if cash is not None and self.last_cash is not None and abs(cash - self.last_cash) > CASH_TRIGGER_USD:
            reasons.append("cash_change")
        for w in self.memory.watches():
            if evaluate_watch(w.get("condition", ""), self.state):
                reasons.append(f"watch:{w.get('condition')}")
                self.memory.close_watch(w["id"])
        return sorted(set(reasons))

    def _last_duty(self, aid: str) -> Optional[float]:
        """Most recent duty_cycle we commanded for an assembly (from the outbox), if any."""
        rows = self.store.conn.execute("SELECT actions FROM outbox WHERE actions LIKE ? ORDER BY rowid DESC LIMIT 20",
                                       (f"%{aid}%",)).fetchall()
        for r in rows:
            try:
                for a in json.loads(r["actions"]):
                    if a.get("kind") == "set_policy" and a.get("assembly_id") == aid and a.get("duty_cycle") is not None:
                        return float(a["duty_cycle"])
            except Exception:
                continue
        return None

    def _reflex(self, tick: int) -> List[dict]:
        actions = thermal_reflex(self.state.asset_latest())
        # a safety reflex may only LOWER power: never raise a duty cycle someone already cut further
        kept = []
        for a in actions:
            last = self._last_duty(a["assembly_id"])
            if last is None or a["duty_cycle"] < last:
                kept.append(a)
        actions = kept
        if not actions or self.gate.stopped():
            return []
        v = self.gate.check(actions, self.gate_context(0.0), "thermal reflex")
        if v.approved:
            self.dispatcher.dispatch(f"reflex{tick}", 0, actions, "thermal reflex")
            self.memory.record_decision(f"reflex{tick}", tick, actions, v.to_dict(), "thermal reflex", None, None,
                                        None, "reflex")
        return actions

    # deploy_kit is not routine: where a kit goes up is a plan (onward leg, debris), so Launch decides it.
    AUTOPILOT_KINDS = frozenset({"bind_site_autonomy", "set_policy", "repair_assembly"})
    AUTOPILOT_REPAIR_BELOW = 0.75

    def _autopilot_actions(self) -> List[tuple]:
        """Deterministic follow-through that needs no judgement: pending handoffs (bind site autonomy, set
        duty cycle) and ready repairs. Returns [(reason, [actions])]."""
        out: List[tuple] = []
        if self.handoff is not None:
            try:
                for it in self.handoff.pending():
                    acts = [s["action"] for s in it.get("steps") or [] if isinstance(s.get("action"), dict)]
                    acts = [x for x in acts if x.get("kind") in self.AUTOPILOT_KINDS
                            and "<" not in json.dumps(x)]
                    if acts:
                        out.append((f"handoff {it.get('type')} {it.get('assembly_id') or it.get('kit_id')}", acts))
            except Exception:
                log.exception("autopilot handoff scan failed")
        if self.repair is not None:
            try:
                for r in self.repair.plan():
                    act = r.get("action")
                    if (r.get("ready") and isinstance(act, dict) and act.get("kind") == "repair_assembly"
                            and (r.get("health") or 1) < self.AUTOPILOT_REPAIR_BELOW):
                        out.append((f"repair {r.get('assembly_id')} at {r.get('health'):.2f}", [act]))
            except Exception:
                log.exception("autopilot repair scan failed")
        return out

    def _autopilot(self, tick: int) -> List[dict]:
        if self.gate.stopped():
            return []
        sent: List[dict] = []
        recent = getattr(self, "_auto_sent", {})
        self._auto_sent = {k: t for k, t in recent.items() if tick - t < 15}
        for reason, acts in self._autopilot_actions():
            key = json.dumps(acts, sort_keys=True)
            if key in self._auto_sent:
                continue
            self._auto_sent[key] = tick
            with self.org.lock:
                res = self.org.execute(f"auto{tick}", "autopilot", acts, f"AUTOPILOT: {reason}", tick)
            log.info("autopilot %s -> %s", reason, res.get("status") if isinstance(res, dict) else res)
            sent += acts
        return sent

    def _money_text(self) -> str:
        """Deterministic unit economics: where income comes from and what one more revenue satellite earns."""
        import re as _re
        conn = self.store.conn
        rows = conn.execute("SELECT tick, data FROM packets WHERE kind='telemetry_pulse' ORDER BY rowid DESC "
                            "LIMIT 400").fetchall()
        if len(rows) < 2:
            return ""
        t1, d1 = rows[0]["tick"], json.loads(rows[0]["data"])
        t0, d0 = next(((r["tick"], json.loads(r["data"])) for r in rows if r["tick"] <= t1 - 50),
                      (rows[-1]["tick"], json.loads(rows[-1]["data"])))
        dt = max(1, t1 - t0)
        beam = ((d1.get("beamed_power_revenue_usd") or 0) - (d0.get("beamed_power_revenue_usd") or 0)) / dt
        comp = ((d1.get("orbital_compute_revenue_usd") or 0) - (d0.get("orbital_compute_revenue_usd") or 0)) / dt
        burn = ((d1.get("cash") or 0) - (d0.get("cash") or 0)) / dt
        left = max(0, MATCH_END - t1)
        rec = [r["summary"] for r in conn.execute(
            "SELECT summary FROM action_receipts WHERE ok=1 ORDER BY rowid DESC LIMIT 400").fetchall()]

        def last_cost(prefix: str, needle: str = "") -> float:
            for x in rec:
                if x.startswith(prefix) and needle in x:
                    m = _re.search(r"for \$([\d,.]+)", x)
                    if m:
                        return float(m.group(1).replace(",", ""))
            return 0.0
        kit = last_cost("packed payload kit", "SunSat") or 99_900.0
        vehicle = last_cost("built ", "starter") or last_cost("built ") or 179_000.0
        fuel = 0.0
        tick_rows = conn.execute("SELECT tick, summary FROM action_receipts WHERE ok=1 AND summary LIKE 'bought %t %' "
                                 "ORDER BY rowid DESC LIMIT 6").fetchall()
        if tick_rows:
            tk = tick_rows[0]["tick"]
            for r in tick_rows:
                m = _re.search(r"for \$([\d,.]+)", r["summary"])
                if r["tick"] == tk and m:
                    fuel += float(m.group(1).replace(",", ""))
        fuel = fuel or 106_000.0
        sats = sum(1 for a in (self.state.asset_latest() or {}).values()
                   if "sunsat" in str(a.get("label", "")).lower() or str(a.get("label", "")).lower().startswith("g1"))
        per_sat = beam / max(1, sats)
        all_in = kit + vehicle + fuel
        earn = per_sat * left
        pay = all_in / per_sat if per_sat > 0 else None
        return (f"MONEY: income ${beam:,.0f}/tick beamed power ({sats} sat(s), ${per_sat:,.0f}/tick each) + ${comp:,.0f}/tick "
                f"compute; net cash change ${burn:,.0f}/tick; revenue from other teams so far: none. {left} ticks left. "
                f"One more SunSat all-in ~${all_in:,.0f} (kit ${kit:,.0f} + vehicle ${vehicle:,.0f} + fuel ${fuel:,.0f})"
                + (f" -> ~${earn:,.0f} by match end before price saturation, payback ~{pay:,.0f} ticks" if pay else "")
                + ". Each extra sat lowers price (P=base/(1+0.65Q/Qcap)); check estimate_beamed_revenue and keep "
                  "the reserve floor.")

    def _cycle_running(self) -> bool:
        f = getattr(self, "_cycle_future", None)
        return f is not None and not f.done()

    def _harvest_cycle(self) -> Any:
        f = getattr(self, "_cycle_future", None)
        if f is None or not f.done():
            return None
        self._cycle_future = None
        try:
            return f.result()
        except Exception:
            log.exception("background cycle crashed")
            return None

    def tick_once(self) -> dict:
        tick = self.state.tick()
        out: dict = {"tick": tick, "reflex_actions": [], "cycle": self._harvest_cycle(), "trigger": None}
        if tick is None or tick == self.last_tick:
            return out
        out["reflex_actions"] = self._reflex(tick)
        try:
            out["autopilot_actions"] = self._autopilot(tick)
        except Exception:
            log.exception("autopilot failed")
        if tick - getattr(self, "_last_shift_check", -10**9) >= 10:
            self._last_shift_check = tick
            try:
                from .playbooks import check_shift
                shift = check_shift(self.store, self.state, tick)
                if shift:
                    self._pending_shift = shift
                    log.info("market shift: top playbook is now %s", shift)
            except Exception:
                log.exception("playbook shift check failed")
        if self._cycle_running():  # meetings run in the background; reflexes/autopilot keep going every tick
            self._pending_reasons = (getattr(self, "_pending_reasons", []) + self._triggers(tick))[-20:]
            self.last_tick = tick
            return out
        reasons = list(dict.fromkeys(getattr(self, "_pending_reasons", []) + self._triggers(tick)))
        self._pending_reasons = []
        wake_launch = False
        try:  # a ready launch wakes Launch (and the CEO, via its proposal) at once, at most every 10 ticks
            if self._ready_launch() and tick - self.last_run.get("launch", -10**9) >= 10:
                wake_launch = True
                reasons.append("ready_launch")
        except Exception:
            pass
        shift = getattr(self, "_pending_shift", None)
        self._pending_shift = None
        if shift:
            reasons.append(f"alert:playbook_shift:{shift}")
        alert = any(r.startswith("alert:") or r.startswith("watch:") for r in reasons)
        due = due_departments(tick, self.last_run, alert)
        if shift and "review" not in due:
            due.append("review")
        if reasons and not due:
            due = ["ops", "market"]
        if wake_launch and "launch" not in due:
            due.append("launch")
        due += self._due_supervisors(tick, alert)
        if due:
            trigger = ",".join(reasons) or "cadence"
            out["trigger"] = trigger
            log.info("tick %s: convening %s (trigger=%s)", tick, due, trigger)
            if self.background_cycles:
                from concurrent.futures import ThreadPoolExecutor
                if getattr(self, "_cycle_pool", None) is None:
                    self._cycle_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cycle")
                self._cycle_future = self._cycle_pool.submit(self.org.run_cycle, tick, trigger, due)
            else:
                out["cycle"] = self.org.run_cycle(tick, trigger, due)
            for k in due:
                self.last_run[k] = tick
        self.last_tick = tick
        self.last_cash = self.state.cash()
        return out

    def _due_supervisors(self, tick: int, alert: bool) -> List[str]:
        """Spawn/retire field supervisors from live state (one per off-Earth node, one per flight)."""
        try:
            from .supervisors import build_supervisors
            home = self.launch.home_spaceport() if self.launch is not None else None
            sups = build_supervisors((self.state.asset_latest() or {}).values(), home_node=home)
        except Exception:
            log.exception("supervisor build failed")
            return []
        for k in [k for k in self.org.departments if k.startswith(("sup:", "flt:")) and k not in sups]:
            del self.org.departments[k]
            log.info("retired supervisor %s", k)
        due = []
        for k, d in sups.items():
            if k not in self.org.departments:
                log.info("spawned supervisor %s for %s", k, sorted(d.scope_assets))
            self.org.departments[k] = d
            last = self.last_run.get(k)
            if last is None or tick - last >= d.cadence_ticks or alert:
                due.append(k)
        return due

    def run(self, iters: Optional[int] = None, sleep_s: float = 1.0) -> None:
        n = 0
        mode = "LIVE" if self.live else "DRY-RUN"
        log.info("organization runner started (%s); departments: %s", mode, [d.key for d in DEPARTMENTS])
        self.background_cycles = iters is None
        while iters is None or n < iters:
            try:
                res = self.tick_once()
                cyc = res.get("cycle")
                if cyc is not None:
                    log.info("cycle %s done: $%.2f LLM; %s", cyc.cycle_id, cyc.cost_usd,
                             {k: r.stop_reason for k, r in cyc.runs.items()})
            except Exception:
                log.exception("runner tick failed; continuing")
            n += 1
            time.sleep(sleep_s)
