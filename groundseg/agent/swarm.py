"""Swarm organization cycle: departments (in parallel) -> CEO capital allocation -> gate -> dispatch.

One cycle:
  1. Sense     — code builds the shared state digest.
  2. Propose   — due departments run in parallel. Each sees the digest, its memos, budget and past
                 proposals; it may run routine actions within petty cash, file capex proposals,
                 post memos to other departments and record lessons.
  3. Allocate  — the CEO reviews pending proposals, sets department budgets and approves/rejects.
  4. Execute   — approved batches go through the policy gate (code) and the idempotent dispatcher.
  5. Learn     — every decision, proposal status, spend and LLM cost is journaled; the next
                 cycle's digest shows the outcomes.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from .gate import GateContext, PolicyGate
from .llm import MODEL, AgentRun, AgentTool, run_agent
from .memory import AgentMemory
from .org import BY_KEY, CEO_LLM_CAP_USD, CEO_READ_TOOLS, DEPARTMENTS, TOTAL_LLM_CAP_USD, Department

log = logging.getLogger("groundseg.agent.swarm")

CHARTER = """You are part of the autonomous management team of {company}, a company in the Space Race
simulation (a shared 10-year solar-system economy, 10,080 ticks, 8.64 sim-hours per tick). No human is in
the loop: your team's decisions are executed for real with the company's in-game money.

OBJECTIVE: maximise the company's Net Economic Value (NEV) at match end (tick 10080), risk-adjusted.
NEV = liquid cash + escrow + 1.10 x active off-Earth infrastructure (assets at <=5% health are wrecks
valued at 0.05x) + fleets, stowed kits, recovered boosters, secondary pads + conservative stockpiles - debt.

ORGANIZATION (hub-and-spoke with a shared memo board):
- CEO / Capital Committee: approves capex proposals, sets each department's budget, writes strategy.
- Market Intelligence, Engineering & Design, Launch & Logistics, Fleet Operations, Treasury & Trading,
  Business Development, Exploration & Research. Each department owns specific game actions and may only
  act with those.
- Risk & Audit is enforced by code (the policy gate), which you cannot override. It rejects a batch if:
  the kill switch is on; any action fails the server schema; it draws credit; cash after the batch would be
  under the reserve floor (at least $500,000); the cycle or the last hour would exceed its spending cap;
  it launches more than one kit of a (blueprint, destination) pair with under 10 ticks of measured history
  (pilot rule); or it repeats a known-losing pair without "NEW EVIDENCE:" in the rationale. Test stands share
  a test budget. The current caps, floor and test budget are in the digest (SPENDING LIMITS); the CEO can
  retune them within hard bounds that scale with cash. A rejection comes back with the reason: fix and
  resubmit, or drop it.

SPEED AND SCALE: an AUTOPILOT now executes routine follow-through without a meeting (deploying kits that reached orbit, binding site autonomy, duty cycles, ready repairs), so spend your turns on the next decision, not on bookkeeping. Keep the pipeline full: while one vehicle flies, the next should be building or fuelling, and run independent projects in parallel (a launch chain, a revenue asset, a deal) instead of one at a time. A pad with nothing building, or a ready vehicle waiting for a meeting, is lost time. When you approve a chain, approve every step you can in the same cycle.

MILESTONES FIRST: the competition is judged on how far the company gets — first orbit, then escape, safe
return and sustained industry — as well as NEV. A milestone that is ready to attempt outranks new ventures.
- Finish what is in flight before starting something new: once a vehicle is built, its flight software has
  passed the test stand and a kit is packed, the hardware is a sunk cost and the only open decision is the
  remaining fuel/launch cost. A short-term market price dip is not a reason to hold a ready launch; a failed
  stand test, bad weather or a safety/gate rejection is.
- When a ready launch exists and weather is clear, the whole chain (bind flight software, fuel buys, refuel,
  launch_transit) should be proposed and approved in the same cycle. Do not open a new venture while a ready
  milestone is waiting.
- Each department owns one step; if your step is blocking a milestone, do it this cycle rather than asking.
- Time is the scarcest resource. The digest's TIMING line converts ticks to real minutes and shows the real
  judging deadline. The game clock keeps running while you deliberate (~20-40 ticks per cycle), weather windows
  are counted in ticks, and every cycle spent re-analysing a ready decision is lost. Decide with the evidence
  you have; prefer a reversible step now over a perfect plan later.

HOW TO WORK:
- Base decisions on measured evidence (asset history, receipts, market data, economics tool), not hopes.
  Pilot one unit before scaling. Holding cash is a valid choice; a stand-tested launch is not a bad launch.
- HTTP acceptance means queued only; receipts in later digests prove success. Off-Earth commands are
  store-and-forward. Off-Earth assemblies need site autonomy bound and heat management.
- Coordinate through memos: tell the department that owns an action what you need from it.
- Record a lesson when a result surprises you or contradicts a lesson.
- Be concise. Always end by calling `finish` with a short report: what you did, expected NEV effect, what to
  check next time.
"""

ROUTINE_NOTE = ("You may run routine actions directly with `execute_routine` (petty cash ${petty:,.0f} per cycle, "
                "no CEO approval). Anything bigger goes in `submit_proposal` for the CEO.")
NO_ROUTINE_NOTE = "You have no petty cash: anything that acts goes in `submit_proposal` for the CEO."

CEO_ROLE = """YOUR ROLE: CEO and Capital Committee. You allocate the company's capital across departments.
Each cycle: read the digest and the pending proposals; set department budgets (`set_budget`; the sum of all
budgets cannot exceed cash minus the reserve floor); approve or reject each pending proposal with `decide`
(approval spends from the proposing department's budget and sends the batch through the gate). Prefer
proposals with measured evidence, short payback relative to remaining ticks and remaining asset lifetime, and
limited downside. Reject vague or duplicate proposals with a note saying what evidence would change your mind.
Write a strategy memo (`post_memo` to "all") when direction changes. Reinvest realized revenue into what is
measurably working; cut what is not. You also own the risk limits: `get_spending_limits` shows the per-cycle
cap, per-hour cap, test-stand budget and reserve floor with their allowed ranges; `set_spending_limits`
retunes them (code clamps to hard bounds and logs every change). Raise caps only for a specific, evidenced
project that needs it (e.g. a vehicle that costs more than the cycle cap) and lower them after big losses;
raise the test budget when flight software needs more stand iterations before a launch."""


def _tool(name: str, description: str, properties: dict, required: List[str], handler: Callable) -> AgentTool:
    return AgentTool(name=name, description=description,
                     input_schema={"type": "object", "properties": properties, "required": required,
                                   "additionalProperties": False},
                     handler=handler)


ACTIONS_PROP = {"type": "array", "items": {"type": "object"},
                "description": "Game actions, each {\"kind\": <action kind>, ...fields}. Use get_action_schema."}


@dataclass
class CycleOutcome:
    cycle_id: str
    tick: Optional[int]
    trigger: str
    runs: Dict[str, AgentRun]
    cost_usd: float


class Organization:
    def __init__(self, client: Any, memory: AgentMemory, gate: PolicyGate, dispatcher: Any,
                 read_tools: List[Any], gate_context: Callable[[float], GateContext],
                 estimate_cost: Callable[[List[dict]], float], digest_fn: Callable[[], str],
                 cash_fn: Callable[[], Optional[float]], test_stand: Optional[Callable[[str, dict], dict]] = None,
                 departments: List[Department] = DEPARTMENTS, parallel: int = 4, model: str = MODEL,
                 reserve_floor: float = 500_000.0, safety: Any = None, company: str = "our company",
                 limits: Any = None,
                 pre_cycle: Optional[Callable[[Optional[int]], None]] = None):
        self.client, self.memory, self.gate, self.dispatcher = client, memory, gate, dispatcher
        self.read_tools = {t.name: t for t in read_tools}
        self.gate_context, self.estimate_cost = gate_context, estimate_cost
        self.digest_fn, self.cash_fn, self.test_stand = digest_fn, cash_fn, test_stand
        self.departments = {d.key: d for d in departments}
        self.parallel, self.model, self.reserve_floor = parallel, model, reserve_floor
        self.safety, self.pre_cycle, self.limits = safety, pre_cycle, limits
        self.charter = CHARTER.replace("{company}", company)
        self.lock = threading.RLock()
        self._cycle_batches = 0
        self._cycle_spent = 0.0
        self._petty_spent: Dict[str, float] = {}
        self._batches: Dict[str, int] = {}

    # ------------------------------------------------------------------ execution path
    def _next_batch(self, scope: str) -> int:
        n = self._batches.get(scope, 0)
        self._batches[scope] = n + 1
        return n

    def execute(self, cycle_id: str, dept: str, actions: List[dict], rationale: str, tick: Optional[int],
                proposal_id: Optional[int] = None) -> dict:
        """Safety layer + gate + dispatch one batch. Caller must hold self.lock."""
        scope = f"{cycle_id}-{dept}"
        if self.safety is not None:
            try:
                blocks = self.safety.check(actions, tick, self._cycle_batches)
            except Exception as e:  # a safety bug must fail closed, not open
                log.exception("safety check failed")
                blocks = [f"safety layer error: {type(e).__name__}"]
            if blocks:
                verdict = {"approved": False, "est_cost": self.estimate_cost(actions), "reasons": blocks,
                           "flags": ["safety"]}
                self.memory.record_decision(scope, tick, actions, verdict, rationale, None, None, None,
                                            "rejected_by_safety")
                if proposal_id is not None:
                    self.memory.set_proposal_status(proposal_id, "safety_rejected", "; ".join(blocks))
                return {"_error": True, "status": "rejected_by_safety", "reasons": blocks}
        durable = getattr(self, "durable_gate", None)
        if durable is not None:
            try:
                dblock = durable.check(actions, dept, tick, {"est_cost_usd": self.estimate_cost(actions),
                                                            "cash_usd": self.cash_fn()})
            except Exception:
                log.exception("durable gate failed")
                dblock = []
            if dblock:
                verdict = {"approved": False, "est_cost": self.estimate_cost(actions), "reasons": dblock,
                           "flags": ["durable"]}
                self.memory.record_decision(scope, tick, actions, verdict, rationale, None, None, None,
                                            "rejected_by_durable")
                if proposal_id is not None:
                    self.memory.set_proposal_status(proposal_id, "gate_rejected", "durable: " + "; ".join(dblock))
                return {"_error": True, "status": "rejected_by_durable", "reasons": dblock}
        precheck = getattr(self, "precheck", None)
        if precheck is not None:
            try:
                pre = precheck(actions) or []
            except Exception:
                log.exception("precheck failed")
                pre = []
            if pre:
                verdict = {"approved": False, "est_cost": self.estimate_cost(actions), "reasons": pre,
                           "flags": ["precondition"]}
                self.memory.record_decision(scope, tick, actions, verdict, rationale, None, None, None,
                                            "rejected_by_precheck")
                if proposal_id is not None:
                    self.memory.set_proposal_status(proposal_id, "gate_rejected", "precheck: " + "; ".join(pre))
                return {"_error": True, "status": "rejected_by_precheck", "reasons": pre}
        ctx = self.gate_context(self._cycle_spent)
        verdict = self.gate.check(actions, ctx, rationale)
        if not verdict.approved:
            self.memory.record_decision(scope, tick, actions, verdict.to_dict(), rationale, None, None, None,
                                        "rejected_by_gate")
            if proposal_id is not None:
                self.memory.set_proposal_status(proposal_id, "gate_rejected", "; ".join(verdict.reasons))
            return {"_error": True, "status": "rejected_by_gate", "reasons": verdict.reasons,
                    "est_cost": verdict.est_cost}
        res = self.dispatcher.dispatch(scope, self._next_batch(scope), actions, rationale[:200])
        self._cycle_batches += 1
        status = res.get("status", "unknown")
        if status in ("queued", "dry_run") and verdict.est_cost > 0:
            self._cycle_spent += verdict.est_cost
            self.memory.record_spend(tick, verdict.est_cost, f"{dept}:{'capex' if proposal_id else 'routine'}")
        self.memory.record_decision(scope, tick, actions, verdict.to_dict(), rationale, None, None,
                                    res.get("idempotency_key"), status)
        if proposal_id is not None:
            self.memory.set_proposal_status(proposal_id, "executed" if status in ("queued", "dry_run") else status,
                                            f"dispatch={status}")
        return {"status": status, "est_cost": verdict.est_cost, "flags": verdict.flags,
                "idempotency_key": res.get("idempotency_key")}

    # ------------------------------------------------------------------ tool builders
    def _locked(self, fn: Callable[[dict], Any]) -> Callable[[dict], Any]:
        def wrapper(inp: dict) -> Any:
            with self.lock:
                return fn(inp)
        return wrapper

    def _read_handler(self, fn: Callable[[dict], Any]) -> Callable[[dict], Any]:
        def wrapper(inp: dict) -> Any:
            with self.lock:
                out = fn(inp)
            if isinstance(out, dict) and "error" in out and len(out) <= 3:
                return dict(out, _error=True)
            return out
        return wrapper

    def _read(self, names) -> List[AgentTool]:
        wanted = list(names) + ([] if "get_action_schema" in names else ["get_action_schema"])
        out = []
        for n in wanted:
            t = self.read_tools.get(n)
            if t is not None:
                out.append(AgentTool(t.name, t.description, t.input_schema, self._read_handler(t.handler)))
        return out

    def _common_tools(self, who: str, cycle_id: str, tick: Optional[int]) -> List[AgentTool]:
        def post_memo(inp):
            mid = self.memory.post_message(who, inp["to"], inp["body"][:2000], cycle_id)
            return {"memo_id": mid}

        def record_lesson(inp):
            return {"lesson_id": self.memory.add_lesson(inp["text"][:600], inp["evidence"][:600], tick)}

        def set_watch(inp):
            return {"watch_id": self.memory.add_watch(inp["condition"][:200], f"{who}: {inp['note'][:300]}", tick)}

        def finish(inp):
            return {"ok": True}

        to_enum = ["all", "ceo"] + list(BY_KEY)
        return [
            _tool("post_memo", "Post a memo to another department, the CEO, or all.",
                  {"to": {"type": "string", "enum": to_enum}, "body": {"type": "string"}}, ["to", "body"],
                  self._locked(post_memo)),
            _tool("record_lesson", "Save a lesson learned (shown to every agent every cycle).",
                  {"text": {"type": "string"}, "evidence": {"type": "string"}}, ["text", "evidence"],
                  self._locked(record_lesson)),
            _tool("set_watch", "Wake the organization early when a condition becomes true, e.g. "
                  "'asm-37735.health < 0.5' or 'cash < 800000'.",
                  {"condition": {"type": "string"}, "note": {"type": "string"}}, ["condition", "note"],
                  self._locked(set_watch)),
            _tool("finish", "End your turn with a short report.", {"report": {"type": "string"}}, ["report"], finish),
        ]

    def _department_tools(self, d: Department, cycle_id: str, tick: Optional[int]) -> List[AgentTool]:
        def own_check(actions: List[dict]) -> Optional[str]:
            if not isinstance(actions, list) or not actions:
                return "actions must be a non-empty list"
            bad = sorted({str(a.get("kind")) for a in actions if not isinstance(a, dict) or a.get("kind") not in d.owned_actions})
            if bad:
                return f"{d.name} does not own action kinds {bad}; ask the owning department by memo"
            if d.scope_assets:
                out = sorted({str(a.get("assembly_id")) for a in actions
                              if str(a.get("assembly_id")) not in d.scope_assets})
                if out:
                    return f"{d.name} may only act on {sorted(d.scope_assets)}; not {out}"
            if d.key != "ops":
                for a in actions:
                    if a.get("kind") == "set_policy" and a.get("duty_cycle") is not None:
                        cut = self._recent_lower_duty(str(a.get("assembly_id")), float(a["duty_cycle"]), tick)
                        if cut is not None:
                            return (f"duty_cycle {a['duty_cycle']} on {a.get('assembly_id')} would RAISE a cut to {cut} made "
                                    "in the last 20 ticks; only Fleet Operations (thermal owner) may raise it. Memo 'ops' "
                                    "with your reason instead.")
            return None

        def submit_proposal(inp):
            err = own_check(inp["actions"])
            if err:
                return {"_error": True, "error": err}
            schema_errs = self.gate.schema.validate_batch(inp["actions"])
            if schema_errs:
                return {"_error": True, "error": "schema: " + "; ".join(schema_errs[:5])}
            est = self.estimate_cost(inp["actions"])
            pid = self.memory.record_proposal(cycle_id, d.key, inp["title"][:200], inp["actions"], est,
                                              inp.get("expected_value_usd"), inp.get("confidence"),
                                              inp["rationale"][:3000], inp.get("evidence", "")[:2000])
            return {"proposal_id": pid, "est_cost": est, "status": "proposed (CEO decides this cycle)"}

        tools = self._read(d.read_tools)
        if d.owned_actions:
            tools.append(_tool(
                "submit_proposal", "File a capex/strategic proposal for the CEO: a batch of actions you own, "
                "with rationale, expected NEV gain and evidence.",
                {"title": {"type": "string"}, "actions": ACTIONS_PROP, "rationale": {"type": "string"},
                 "expected_value_usd": {"type": "number"}, "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                 "evidence": {"type": "string"}},
                ["title", "actions", "rationale", "expected_value_usd", "confidence"], self._locked(submit_proposal)))
        if d.petty_cash_per_cycle > 0:
            def execute_routine(inp):
                err = own_check(inp["actions"])
                if err:
                    return {"_error": True, "error": err}
                est = self.estimate_cost(inp["actions"])
                spent = self._petty_spent.get(d.key, 0.0)
                if spent + est > d.petty_cash_per_cycle:
                    return {"_error": True, "error": f"petty cash exceeded: ${spent:,.0f} spent + ${est:,.0f} > "
                                                     f"${d.petty_cash_per_cycle:,.0f}; submit a proposal instead"}
                res = self.execute(cycle_id, d.key, inp["actions"], inp["rationale"], tick)
                if res.get("status") in ("queued", "dry_run"):
                    self._petty_spent[d.key] = spent + est
                return res
            tools.append(_tool("execute_routine", "Run routine actions you own now, within petty cash.",
                               {"actions": ACTIONS_PROP, "rationale": {"type": "string"}}, ["actions", "rationale"],
                               self._locked(execute_routine)))
        if d.key == "exploration" and self.test_stand is not None:
            def run_test_stand(inp):
                ctx = self.gate_context(self._cycle_spent)
                v = self.gate.check_test_stand(inp["kind"], ctx)
                if not v.approved:
                    return {"_error": True, "reasons": v.reasons}
                out = self.test_stand(inp["kind"], inp["body"])
                self.memory.record_spend(tick, v.est_cost, "test_stand")
                self._cycle_spent += v.est_cost
                return out
            tools.append(_tool("run_test_stand", "Run a paid hardware-in-the-loop test stand ($2,000 flight, $750 "
                               "autonomy; $5,000 total budget). Malformed bodies are rejected free. BODY FORMATS: "
                               "flight = {blueprint_id (required, e.g. 'bp-38821'), phase (required: ascent | "
                               "booster_landing | powered_descent | atmospheric_reentry | orbital_docking), program_id "
                               "(an uploaded GNC program id like 'gnc-38829') OR script, payload_mass_t, fuel_fraction "
                               "(0-1), launch_azimuth_deg, spaceport_id, wind_shear_ms, dispersion_seed, booster_program_id}. "
                               "autonomy = {program_id (uploaded site autonomy id like 'edge-38640') OR code, scenario "
                               "(lunar_night | cme_storm | cryo_boiloff | silica_glaze | high_heat | kessler_debris | "
                               "orbital_conjunction), seed, ticks (1-72)}. Use the ids from the upload receipts "
                               "(get_receipts).",
                               {"kind": {"type": "string", "enum": ["flight", "autonomy"]}, "body": {"type": "object"}},
                               ["kind", "body"], self._locked(run_test_stand)))
        return tools + self._common_tools(d.key, cycle_id, tick)

    def _ceo_tools(self, cycle_id: str, tick: Optional[int]) -> List[AgentTool]:
        def list_proposals(inp):
            return self._pending()

        def set_budget(inp):
            dept, amount = inp["department"], float(inp["amount"])
            if dept not in self.departments:
                return {"_error": True, "error": f"unknown department {dept}"}
            cash = self.cash_fn()
            if cash is None:
                return {"_error": True, "error": "cash unknown; cannot allocate"}
            others = sum(self.memory.department_budget(k) for k in self._core_keys() if k != dept)
            room = max(0.0, cash - self.reserve_floor - others)
            if amount < 0 or amount > room:
                return {"_error": True, "error": f"amount must be between 0 and ${room:,.0f} (cash ${cash:,.0f} - "
                                                 f"reserve ${self.reserve_floor:,.0f} - other budgets ${others:,.0f})"}
            self.memory.set_department_budget(dept, amount, inp["reason"][:500])
            return {"department": dept, "budget": amount}

        def decide(inp):
            pid, decision = int(inp["proposal_id"]), inp["decision"]
            prop = next((p for p in self.memory.proposals(limit=200) if int(p["id"]) == pid), None)
            if prop is None or prop.get("status") != "proposed":
                return {"_error": True, "error": f"proposal {pid} is not pending"}
            if decision == "reject":
                self.memory.set_proposal_status(pid, "rejected", inp.get("note", "")[:500])
                self.memory.post_message("ceo", prop["department"], f"Rejected proposal {pid} '{prop['title']}': "
                                         f"{inp.get('note', '')}"[:1500], cycle_id)
                return {"proposal_id": pid, "status": "rejected"}
            dept = prop["department"]
            est = float(prop.get("est_cost") or 0.0)
            budget = self.memory.department_budget(dept)
            if est > budget:
                return {"_error": True, "error": f"{dept} budget ${budget:,.0f} < proposal cost ${est:,.0f}; "
                                                 f"raise it with set_budget first or reject"}
            res = self.execute(cycle_id, dept, prop["actions"], f"[CEO approved #{pid}] {prop['rationale']}", tick,
                               proposal_id=pid)
            if res.get("status") in ("queued", "dry_run") and est > 0:
                self.memory.set_department_budget(dept, budget - est, f"spent on proposal {pid}")
            self.memory.post_message("ceo", dept, f"Approved proposal {pid} '{prop['title']}': dispatch "
                                     f"{res.get('status')} {res.get('reasons', '')}"[:1500], cycle_id)
            return res

        tools = self._read(CEO_READ_TOOLS)
        tools += [
            _tool("list_proposals", "List pending proposals (all departments).", {}, [], self._locked(list_proposals)),
            _tool("set_budget", "Set a department's capital budget (spending authority for approved proposals).",
                  {"department": {"type": "string", "enum": self._core_keys()}, "amount": {"type": "number"},
                   "reason": {"type": "string"}}, ["department", "amount", "reason"], self._locked(set_budget)),
            _tool("decide", "Approve (executes through the gate, spends the department's budget) or reject a "
                  "pending proposal.",
                  {"proposal_id": {"type": "integer"}, "decision": {"type": "string", "enum": ["approve", "reject"]},
                   "note": {"type": "string"}}, ["proposal_id", "decision"], self._locked(decide)),
        ]
        if self.limits is not None:
            def get_limits(inp):
                return self.limits.describe() | {"recent_changes": self.limits.history(5)}

            def set_limits(inp):
                req = {k: inp.get(k) for k in ("max_spend_per_cycle", "max_spend_per_hour", "test_budget",
                                               "reserve_floor")}
                out = self.limits.set(req, inp["reason"], tick)
                if not out.get("_error") and out.get("applied"):
                    self.memory.post_message("ceo", "all", f"Spending limits changed: {out['applied']} "
                                             f"({inp['reason']})"[:1500], cycle_id)
                return out
            num = {"type": "number"}
            tools.append(_tool("get_spending_limits", "Current gate limits and the allowed range for each.", {}, [],
                               get_limits))
            tools.append(_tool("set_spending_limits", "Retune gate limits (any subset). Values outside the hard "
                               "bounds are clamped; every change is logged and announced.",
                               {"max_spend_per_cycle": num, "max_spend_per_hour": num, "test_budget": num,
                                "reserve_floor": num, "reason": {"type": "string"}}, ["reason"],
                               self._locked(set_limits)))
        return tools + self._common_tools("ceo", cycle_id, tick)

    # ------------------------------------------------------------------ prompts
    def _pending(self) -> List[dict]:
        out = []
        for p in self.memory.proposals(status="proposed", limit=50):
            out.append({k: p.get(k) for k in ("id", "department", "title", "est_cost", "expected_value",
                                               "confidence", "rationale", "evidence", "actions", "cycle_id")})
        return out

    def _budgets(self) -> Dict[str, float]:
        return {k: self.memory.department_budget(k) for k in self._core_keys()}

    def _recent_lower_duty(self, aid: str, duty: float, tick: Optional[int]) -> Optional[float]:
        """The most recent duty cut on `aid` within 20 ticks if `duty` would raise it, else None."""
        if tick is None:
            return None
        try:
            rows = self.memory.store.conn.execute(
                "SELECT actions FROM outbox WHERE created_tick >= ? AND actions LIKE ? ORDER BY rowid DESC LIMIT 20",
                (tick - 20, f"%{aid}%")).fetchall()
        except Exception:
            return None
        for r in rows:
            try:
                for a in json.loads(r["actions"]):
                    if a.get("kind") == "set_policy" and a.get("assembly_id") == aid and a.get("duty_cycle") is not None:
                        last = float(a["duty_cycle"])
                        return last if duty > last else None
            except Exception:
                continue
        return None

    def _lessons_for(self, dept: str) -> str:
        try:
            from .lessonindex import lessons_text
            return lessons_text(self.memory, dept, limit=8)
        except Exception:
            log.exception("lesson selection failed")
            return ""

    def _core_keys(self) -> List[str]:
        """Capital-holding departments (field supervisors hold no budget)."""
        return [k for k in self.departments if not k.startswith(("sup:", "flt:"))]

    def _department_brief(self, d: Department, digest: str, cycle_id: str, trigger: str) -> str:
        memos = self.memory.messages_for(d.key, limit=10)
        mine = [{k: p.get(k) for k in ("id", "title", "status", "status_note", "est_cost")}
                for p in self.memory.proposals(limit=50) if p.get("department") == d.key][:8]
        return (f"CYCLE {cycle_id} (trigger: {trigger})\n\n=== COMPANY STATE ===\n{digest}\n\n"
                f"=== YOUR DEPARTMENT ===\nBudget (capex authority): ${self.memory.department_budget(d.key):,.0f}\n"
                f"Petty cash this cycle: ${d.petty_cash_per_cycle - self._petty_spent.get(d.key, 0.0):,.0f}\n"
                f"Your recent proposals: {json.dumps(mine, default=str)}\n"
                f"Memos to you (newest first): {json.dumps([{k: m.get(k) for k in ('from_dept', 'body')} for m in memos], default=str)}\n"
                f"{self._lessons_for(d.key)}\n")

    def _system(self, d: Department) -> str:
        routine = ROUTINE_NOTE.format(petty=d.petty_cash_per_cycle) if d.petty_cash_per_cycle > 0 else NO_ROUTINE_NOTE
        owned = ", ".join(sorted(d.owned_actions)) or "(none — you advise through memos)"
        return (f"{self.charter}\nYOUR DEPARTMENT: {d.name}\nMISSION: {d.mission}\nDOMAIN KNOWLEDGE: {d.skills}\n"
                f"ACTIONS YOU OWN: {owned}\n{routine}\n")

    # ------------------------------------------------------------------ running
    def _on_cost(self, who: str, cycle_id: str):
        def cb(cost: float, usage: Any) -> None:
            def g(n):
                return int(getattr(usage, n, 0) or 0)
            with self.lock:
                self.memory.record_llm_usage(f"{cycle_id}:{who}", self.model, g("input_tokens"), g("output_tokens"),
                                             g("cache_read_input_tokens"), g("cache_creation_input_tokens"), cost)
                self.memory.record_department_llm(who, cost)
        return cb

    def _over_cap(self, who: str, cap: float) -> bool:
        with self.lock:
            return (self.memory.llm_spend_total() >= TOTAL_LLM_CAP_USD
                    or self.memory.department_llm_spend(who) >= cap)

    def run_department(self, d: Department, digest: str, cycle_id: str, tick: Optional[int], trigger: str) -> AgentRun:
        if self._over_cap(d.key, d.llm_cap_usd):
            return AgentRun(agent=d.key, stop_reason="llm_cap")
        return run_agent(self.client, agent=d.key, system=self._system(d),
                         user=self._department_brief(d, digest, cycle_id, trigger),
                         tools=self._department_tools(d, cycle_id, tick), model=self.model, effort=d.effort,
                         max_turns=20 if d.effort == "high" else 14, on_cost=self._on_cost(d.key, cycle_id))

    def run_ceo(self, digest: str, cycle_id: str, tick: Optional[int], trigger: str) -> AgentRun:
        if self._over_cap("ceo", CEO_LLM_CAP_USD):
            return AgentRun(agent="ceo", stop_reason="llm_cap")
        memos = self.memory.messages_for("ceo", limit=15)
        user = (f"CYCLE {cycle_id} (trigger: {trigger})\n\n=== COMPANY STATE ===\n{digest}\n\n"
                f"=== DEPARTMENT BUDGETS ===\n{json.dumps(self._budgets())}\n\n"
                f"=== PENDING PROPOSALS ===\n{json.dumps(self._pending(), default=str)[:15000]}\n\n"
                f"=== MEMOS TO CEO ===\n{json.dumps([{k: m.get(k) for k in ('from_dept', 'body')} for m in memos], default=str)[:6000]}\n"
                f"{self._lessons_for('ceo')}\n")
        return run_agent(self.client, agent="ceo", system=f"{self.charter}\n{CEO_ROLE}\n", user=user,
                         tools=self._ceo_tools(cycle_id, tick), model=self.model, effort="high", max_turns=16,
                         on_cost=self._on_cost("ceo", cycle_id))

    def run_cycle(self, tick: Optional[int], trigger: str, due: List[str], run_ceo: bool = True) -> CycleOutcome:
        cycle_id = f"c{tick if tick is not None else 'x'}-{int(time.time()) % 100000}"
        self._cycle_spent, self._petty_spent, self._cycle_batches = 0.0, {}, 0
        if self.pre_cycle is not None:
            try:
                self.pre_cycle(tick)
            except Exception:
                log.exception("pre-cycle hook failed")
        digest = self.digest_fn()
        runs: Dict[str, AgentRun] = {}
        depts = [self.departments[k] for k in due if k in self.departments]
        if depts:
            with ThreadPoolExecutor(max_workers=max(1, self.parallel)) as pool:
                futs = {d.key: pool.submit(self.run_department, d, digest, cycle_id, tick, trigger) for d in depts}
                for k, f in futs.items():
                    try:
                        runs[k] = f.result()
                    except Exception as e:  # one department crashing must not stop the company
                        log.exception("department %s crashed", k)
                        runs[k] = AgentRun(agent=k, stop_reason=f"crash:{type(e).__name__}")
        if run_ceo and (self._pending() or not depts):
            runs["ceo"] = self.run_ceo(self.digest_fn(), cycle_id, tick, trigger)
        cost = sum(r.cost_usd for r in runs.values())
        report = "\n".join(f"[{k}] ({r.stop_reason}, ${r.cost_usd:.2f}) {r.text[:600]}" for k, r in runs.items())
        with self.lock:
            self.memory.record_cycle_report(cycle_id, tick, trigger, report, cost)
        return CycleOutcome(cycle_id=cycle_id, tick=tick, trigger=trigger, runs=runs, cost_usd=cost)
