"""Closed learning loop: grade executed decisions against what actually happened, calibrate each
department, and mine lessons from receipts, outcomes and telemetry.

Everything is read from the ground-segment store (never the network).  The only writes are the
``agent_outcomes`` table (one row per graded unit, insert-or-ignore) and lessons added or retired
through ``AgentMemory``.

Grading units
    * an approved proposal: every decision whose rationale starts with ``[CEO approved #<id>]``
      (``swarm.Organization.decide``), plus, as a fallback, outbox rows whose idempotency key contains
      ``-<cycle_id>-<department>-b``;
    * a routine batch (``execute_routine``): one decision with an idempotency key.
    Dry-run / stopped / duplicate dispatches are never graded.  A unit is graded once, when
    ``now - dispatch_tick >= maturity_ticks``; dispatch_tick is the outbox ``created_tick``.

Receipt matching
    Receipts carry no idempotency key, so actions are matched to receipts by content.  For every
    sent outbox action and every unclaimed receipt in ``[dispatch_tick, dispatch_tick + maturity]``
    the score is ``2`` if the summary matches the action kind's verb pattern, ``+3`` per distinctive
    id/name/label of the action found in the summary, ``+1`` per node/commodity found.  A pair needs
    a verb or a distinctive-id hit and a score >= 2.  Pairs are assigned one-to-one greedily (highest
    score, then shortest delay), over ALL sent outbox rows (also ungraded and reflex batches), so two
    units never claim the same receipt.  Claimed receipts are persisted with the grade.

Grade letters
    F  any action receipted failed, or the dispatch was rejected over HTTP
    C  some action has no receipt within the window (unconfirmed), >= 2 demerits, or effect not_achieved
    B  1 demerit;   A  no demerit
    Demerits: cost overrun (actual > 1.3 x estimate, or > $5,000 on a $0 estimate); value shortfall
    (expected > 0 and realized < 50% of it) or, without an expected value, an NEV share <= -$25k -- both
    only when |NEV change vs trend| >= $25k (smaller moves are noise); a created assembly is a wreck
    (2 demerits when all are).

Effect (``effect`` = achieved | not_achieved | unknown; persisted inside ``note`` as "effect <x>")
    A receipt only says the server accepted an action.  Observable effects are checked as well:
    set_policy duty cut (vs the last commanded duty) -> bus_temp_k drops >= 0.5 K within 10 ticks
    (unknown below 320 K: not a thermal measure); repair_assembly -> health rises (or a 'restored'
    receipt); deploy_kit -> a deployed assembly; launch_transit -> ORBIT ACHIEVED / arrived.  Any miss
    makes the unit not_achieved (not a success, at most C).
    ``realized_value`` = company NEV change over the window in excess of the pre-dispatch NEV trend
    (previous window of the same length), divided by the number of units dispatched in the window.
    A coarse, early attribution (None without NEV data); ``nev_delta`` keeps the raw change.

Clocks
    The stream can re-epoch and the server tick can rewind (seen live: epoch 8 -> 9 rewound tick
    2702 -> 2651).  Within the dispatch's epoch the tick window applies; a receipt from a later epoch
    is matched by wall clock instead (packet received_at vs outbox created_at, maturity x 2.5 s x 2).

Trust (``calibration``), in [0, 1]::

    trust = (s + 1) / (n + 2)                   Laplace-smoothed success rate (0.5 with no history)
            x (0.5 + 0.5 * cost_score)          cost_score  = 1 - min(1, |log2(median actual/est)|)
            x (0.75 + 0.25 * value_score)       value_score = clamp(median realized/expected, 0, 1)
            x (0.5 + 0.5 * acceptance)          acceptance  = 1 - gate/safety rejection rate
    An unknown component scores 1 (no penalty): the smoothed success rate already carries the
    uncertainty of a short record.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
import math
import re
import statistics
import time
from typing import Any, Optional

from ..db import Store
from .digest import asset_metrics
from .memory import AgentMemory
from .tools import ToolSpec, _schema, _wrap

log = logging.getLogger("groundseg.agent.learning")

DEFAULT_MATURITY_TICKS = 60
COST_OVERRUN_FRAC = 0.30            # actual > (1 + this) x estimate is an overrun
ZERO_EST_SLACK_USD = 5_000.0        # a $0 estimate is overrun once actual cash exceeds this
VALUE_SHORTFALL = 0.5               # realized < this x expected is a demerit
WRECK_HEALTH = 0.05
SIMILARITY = 0.6                    # difflib ratio above which a lesson is a duplicate
LOW_TRUST = 0.4
LOW_TRUST_MIN_N = 3
TRUST_RECOVERED = 0.6
RETIRE_SUCCESSES = 3
REPEAT_MIN = 2
GRADE_POINTS = {"A": 4.0, "B": 3.0, "C": 2.0, "F": 0.0}
SENT_OUTBOX = ("queued", "ambiguous", "pending")
GRADABLE_DECISIONS = ("queued", "ambiguous", "pending", "rejected")
REJECTED_DECISIONS = ("rejected_by_gate", "rejected_by_safety")
MAX_TRACK_CHARS = 1490
SECONDS_PER_TICK = 2.5              # wall-clock tick length, used only across a stream re-epoch
WALL_WINDOW_FACTOR = 2.0            # wall-clock window = maturity x this (ingest can lag)
CLOCK_SLACK_S = 5.0
VALUE_WEIGHT = 0.25                 # value realization is a noisy, early proxy: it moves trust least
# effect checks (did the action change the world the way it was meant to?)
EFFECT_TEMP_TICKS = 10              # a duty-cycle cut should lower bus_temp_k within this many ticks
EFFECT_TEMP_DROP_K = 0.5            # ... by at least this much below the pre-dispatch reading
EFFECT_LOOKBACK_TICKS = 10          # pre-dispatch reading must be at most this old
EFFECT_HEALTH_RISE = 0.01           # a repair should raise health by at least this
THERMAL_EFFECT_MIN_K = 320.0        # below this bus temp a duty cut is not a thermal measure: effect unknown
EFFECTS = ("achieved", "not_achieved", "unknown")
NEV_SIGNIFICANT_USD = 25_000.0      # NEV vs trend moves smaller than this are noise: they do not grade
# lesson mining over the agent's own process mistakes
REJECT_MIN = 2                      # same normalized gate/safety rejection reason this often -> lesson
DUTY_FLIP_MIN = 3                   # duty-cycle direction reversals on one assembly -> lesson
DUTY_FLIP_WINDOW = 20               # ... counted only when the reversing command came this soon after the last
REFILE_MIN = 3                      # the same proposal title filed this often -> lesson
REFILE_SIMILARITY = 0.85
_EFFECT_RE = re.compile(r"\beffect (achieved|not_achieved|unknown)\b")
_CYCLE_TICK_RE = re.compile(r"(?:^|-)c(\d+)(?:-|$)")

try:  # department keys for calibration; the loop still works if org cannot be imported
    from .org import DEPARTMENTS as _DEPTS
    DEPT_KEYS: tuple[str, ...] = tuple(d.key for d in _DEPTS)
except Exception:  # pragma: no cover
    DEPT_KEYS = ("market", "engineering", "launch", "ops", "treasury", "bizdev", "exploration")

OUTCOMES_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    unit TEXT NOT NULL UNIQUE,
    proposal_id INTEGER,
    decision_ids TEXT NOT NULL DEFAULT '[]',
    department TEXT NOT NULL,
    dispatch_tick INTEGER,
    graded_tick INTEGER,
    kinds TEXT NOT NULL DEFAULT '[]',
    est_cost REAL,
    actual_cost REAL,
    expected_value REAL,
    realized_value REAL,
    nev_delta REAL,
    success INTEGER NOT NULL,
    cost_overrun INTEGER NOT NULL DEFAULT 0,
    failure_reasons TEXT NOT NULL DEFAULT '[]',
    assets TEXT NOT NULL DEFAULT '[]',
    grade TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    outbox_keys TEXT NOT NULL DEFAULT '[]',
    receipts TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_outcomes_proposal ON agent_outcomes(proposal_id);
"""

# verb patterns: does a receipt summary (lower case) talk about this action kind (success or failure)?
KIND_PATTERNS: dict[str, str] = {
    "register_blueprint": r"registered blueprint|blueprint '",
    "design_parametric_vehicle": r"parametric vehicle",
    "upload_flight_software": r"flight software|ascent gnc",
    "bind_flight_software": r"^bound ascent|flight software|gnc",
    "delete_flight_software": r"flight software",
    "upload_site_autonomy": r"site autonomy",
    "bind_site_autonomy": r"^bound edge site autonomy|site autonomy",
    "delete_site_autonomy": r"site autonomy",
    "build_assembly": r"^built |packed payload kit|shipyard|fabricat",
    "commission_shipyard_build": r"shipyard",
    "deploy_kit": r"deployed kit|deploy",
    "refuel_assembly": r"refuel|insufficient (lox|lh2|lch4|rp1|xenon)|stoichiometric|lox:fuel|propellant",
    "transfer_propellant": r"transferred .*propellant|source tanker|propellant",
    "buy_depot_fuel": r"depot|propellant",
    "set_policy": r"policy|duty",
    "repair_assembly": r"repair",
    "scrap_assembly": r"scrap",
    "repack_assembly": r"repack",
    "launch_transit": r"orbit achieved|scrub|launch|transit|arriv|flight|lift-?off",
    "fire_mass_driver": r"mass driver",
    "dock_assemblies": r"dock",
    "undock_assembly": r"undock",
    "scan_surface_swathe": r"scan|swathe",
    "spot_trade": r"^bought |^sold |spot",
    "post_market_order": r"(sell|buy) .*order|market order",
    "cancel_market_order": r"cancel.*order",
    "publish_service_listing": r"published service listing|service listing",
    "cancel_listing": r"cancelled service listing|listing",
    "send_comms": r"comms message",
    "set_earth_pad_tariff": r"tariff",
    "build_earth_pad": r"earth pad|\bpad\b",
    "set_utility_tariff": r"utility|tariff",
    "submit_rfp_bid": r"\brfp\b|\bbid\b",
    "propose_consortium": r"consortium",
    "claim_consortium_leg": r"consortium",
    "propose_p2p_contract": r"p2p|contract",
    "accept_p2p_contract": r"p2p|contract",
    "cancel_p2p_proposal": r"p2p|contract",
    "draw_credit": r"credit",
    "repay_credit": r"credit|repaid",
    "earth_surface_transfer": r"rail|surface transfer",
    "transfer_cargo": r"cargo",
    "transfer_power": r"power",
    "subscribe_power_grid": r"grid|power",
    "set_trusted_peers": r"trusted|peer",
    "set_peering_policy": r"peering",
    "cancel_queued_command": r"command",
    "delete_blueprint": r"blueprint",
}

# receipt summary -> most likely action kind (ordered: first match wins)
INFER_KIND: list[tuple[str, str]] = [
    ("launch_transit", r"scrub|orbit achieved|lift-?off|launch abort"),
    ("repack_assembly", r"repack"),
    ("repair_assembly", r"repair"),
    ("transfer_propellant", r"transferred .*propellant|source tanker"),
    ("refuel_assembly", r"refuel|insufficient (lox|lh2|lch4|rp1|xenon)|stoichiometric|lox:fuel"),
    ("deploy_kit", r"deployed kit"),
    ("build_assembly", r"^built |packed payload kit|shipyard"),
    ("register_blueprint", r"registered blueprint"),
    ("design_parametric_vehicle", r"parametric vehicle"),
    ("bind_site_autonomy", r"^bound edge site autonomy"),
    ("upload_site_autonomy", r"site autonomy"),
    ("bind_flight_software", r"^bound ascent"),
    ("upload_flight_software", r"flight software"),
    ("scrap_assembly", r"scrapped"),
    ("spot_trade", r"^bought |^sold "),
    ("post_market_order", r"batch order|market order"),
    ("publish_service_listing", r"published service listing"),
    ("cancel_listing", r"cancelled service listing"),
    ("send_comms", r"comms message"),
    ("set_earth_pad_tariff", r"pad .*tariff"),
    ("set_policy", r"policy|duty cycle"),
]

STRONG_KEYS = ("name", "label", "assembly_id", "kit_id", "listing_id", "program_id", "order_id", "contract_id",
               "rfp_id", "from_assembly_id", "to_assembly_id", "primary_assembly_id", "secondary_assembly_id",
               "depot_assembly_id", "spacecraft_id", "provider_assembly_id", "shipyard_assembly_id", "command_id",
               "consortium_id", "blueprint_id")
WEAK_KEYS = ("node_id", "spaceport_id", "destination_node", "commodity", "from_spaceport", "to_spaceport",
             "target_node", "propellant")

_COST_RE = re.compile(r"\b(?:for|paid|charged) \$([0-9][0-9,]*(?:\.[0-9]+)?)", re.I)
_BUILT_RE = re.compile(r"\bbuilt '([^']*)' \((asm-[\w-]+)\)", re.I)
_DEPLOYED_RE = re.compile(r"deployed kit (kit-[\w-]+) as '([^']*)' \((asm-[\w-]+)\)", re.I)
_PACKED_RE = re.compile(r"packed payload kit '([^']*)' \((kit-[\w-]+)", re.I)
_APPROVED_RE = re.compile(r"^\[CEO approved #(\d+)\]")
_AUTO_KEY_RE = re.compile(r"\[auto:([^\]]+)\]")
_ID_RE = re.compile(r"\b(?:asm|kit|bp|flt|ord|lst|edge|gnc|msg|imp|pad|co|cmd|rfp|ctr)-[\w-]+", re.I)
_NUM_RE = re.compile(r"[-+]?\d+(?:[.,]\d+)*")
_ATNODE_RE = re.compile(r"at '([^']+)'")


# ------------------------------------------------------------------ helpers
def _f(x: Any) -> Optional[float]:
    try:
        if x is None or isinstance(x, bool):
            return None
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _loads(text: Any, default: Any) -> Any:
    if text is None:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _j(x: Any) -> str:
    return json.dumps(x, separators=(",", ":"), default=str)


def _usd(x: Any) -> str:
    v = _f(x)
    return "?" if v is None else f"${v:,.0f}"


def infer_kind(summary: str) -> str:
    s = (summary or "").lower()
    for kind, pat in INFER_KIND:
        if re.search(pat, s):
            return kind
    return "unknown"


def normalize_error(summary: str) -> str:
    """Error text with ids and numbers masked, so repeats of the same failure group together."""
    s = _ID_RE.sub("<id>", (summary or "").lower())
    s = _NUM_RE.sub("#", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", _NUM_RE.sub("#", (text or "").lower())).strip()


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _norm_text(a), _norm_text(b)).ratio()


def parse_cash(summary: str) -> float:
    """Cash moved by one receipt: '... for $N' (sales count negative).  'cost=$N' in a design receipt
    is a price quote, not spend, and per-tonne prices like '($341/t)' are ignored."""
    s = summary or ""
    total = 0.0
    for m in _COST_RE.finditer(s):
        v = _f(m.group(1).replace(",", ""))
        if v is not None:
            total += v
    if s.lower().startswith("sold "):
        total = -total
    return total


def _dept_of(scope: str) -> str:
    scope = scope or ""
    for k in sorted(DEPT_KEYS, key=len, reverse=True):
        if scope.endswith("-" + k):
            return k
    return scope.rsplit("-", 1)[-1] if "-" in scope else (scope or "unknown")


def _needles(action: dict) -> tuple[list[str], list[str]]:
    strong, weak = [], []
    for k in STRONG_KEYS:
        v = action.get(k)
        if isinstance(v, (str, int)) and not isinstance(v, bool) and len(str(v)) >= 3:
            strong.append(str(v).lower())
    for k in WEAK_KEYS:
        v = action.get(k)
        if isinstance(v, str) and len(v) >= 3:
            weak.append(v.lower())
    return strong, weak


def duty_of(action: dict) -> Optional[float]:
    """duty_cycle of a set_policy action (top level or nested under 'policy'), else None."""
    if not isinstance(action, dict) or action.get("kind") != "set_policy":
        return None
    v = _f(action.get("duty_cycle"))
    if v is None and isinstance(action.get("policy"), dict):
        v = _f(action["policy"].get("duty_cycle"))
    return v


def source_of(key: str, intent: str = "") -> str:
    """Who issued an outbox batch: reflex / autopilot / the department or supervisor scope in the key."""
    k = re.sub(r"-b\d+$", "", key or "")
    it = (intent or "").lower()
    if "reflex" in k or it.startswith("thermal reflex"):
        return "reflex"
    if "autopilot" in k or it.startswith("autopilot"):
        return "autopilot"
    m = re.search(r"-c\d+-\d+-(.+)$", k)
    if m:
        return m.group(1)
    return k.rsplit("-", 1)[-1] or "unknown"


def normalize_reason(text: str) -> str:
    """A rejection reason with ids, amounts and ticks masked, for grouping repeats."""
    return normalize_error(text)[:200]


def _norm_title(title: str) -> str:
    s = re.sub(r"\([^)]*\)", " ", (title or "").lower())          # '(re-file, hour cap now clear)', '(~$179k)'
    s = re.sub(r"\bre-?file[sd]?\b( p#?\d+)?", " ", s)
    s = _ID_RE.sub("<id>", s)
    s = _NUM_RE.sub("#", s)
    return re.sub(r"[\s:;,.]+", " ", s).strip()


def match_score(action: dict, summary: str) -> int:
    """0 = no match.  Verb +2, each distinctive id/name +3, each node/commodity +1 (see module doc)."""
    if not isinstance(action, dict):
        return 0
    s = (summary or "").lower()
    kind = str(action.get("kind") or "")
    pat = KIND_PATTERNS.get(kind)
    if pat is None:
        words = [w for w in kind.split("_") if len(w) > 3 and w not in ("assembly", "earth")]
        pat = "|".join(re.escape(w) for w in words) if words else None
    verb = bool(pat and re.search(pat, s))
    strong, weak = _needles(action)
    hits = sum(1 for n in strong if n in s)
    score = (2 if verb else 0) + 3 * hits + sum(1 for n in weak if n in s)
    if not verb and hits == 0:
        return 0
    return score if score >= 2 else 0


# ================================================================ the loop
class LearningLoop:
    def __init__(self, store: Store, memory: AgentMemory, state: Any = None,
                 maturity_ticks: int = DEFAULT_MATURITY_TICKS):
        self.store = store
        self.memory = memory
        self.state = state
        self.maturity_ticks = max(1, int(maturity_ticks))
        self.conn = store.conn
        self.conn.executescript(OUTCOMES_SCHEMA)
        self.last_retired: list[dict] = []

    # ------------------------------------------------------------ clock
    def _now(self, tick: Optional[int]) -> Optional[int]:
        if tick is not None:
            return int(tick)
        if self.state is not None:
            try:
                t = self.state.tick()
                if t is not None:
                    return int(t)
            except Exception:
                log.debug("state.tick() failed", exc_info=True)
        best = None
        for sql in ("SELECT MAX(tick) AS t FROM telemetry_pulses", "SELECT MAX(tick) AS t FROM action_receipts",
                    "SELECT last_tick AS t FROM cursor WHERE id=1"):
            r = self.conn.execute(sql).fetchone()
            if r is not None and r["t"] is not None:
                best = int(r["t"]) if best is None else max(best, int(r["t"]))
        return best

    # ------------------------------------------------------------ units
    def _units(self) -> list[dict]:
        """Every dispatched (non-dry-run) proposal / routine batch, with its outbox rows."""
        outbox = {r["idempotency_key"]: dict(r) for r in self.conn.execute("SELECT * FROM outbox").fetchall()}
        units: dict[str, dict] = {}
        rows = self.conn.execute(
            "SELECT id, cycle_id, tick, actions, verdict, rationale, idempotency_key, status FROM agent_decisions "
            "WHERE idempotency_key IS NOT NULL ORDER BY id").fetchall()
        for d in rows:
            if d["status"] not in GRADABLE_DECISIONS:
                continue
            m = _APPROVED_RE.match(d["rationale"] or "")
            pid = int(m.group(1)) if m else None
            name = f"p{pid}" if pid is not None else f"d{d['id']}"
            u = units.setdefault(name, {"unit": name, "proposal_id": pid, "decision_ids": [], "outbox": [],
                                        "department": _dept_of(d["cycle_id"]), "decision_tick": d["tick"],
                                        "est_cost": 0.0, "expected_value": None, "decision_actions": []})
            u["decision_ids"].append(int(d["id"]))
            verdict = _loads(d["verdict"], {})
            if pid is None and isinstance(verdict, dict):
                u["est_cost"] += _f(verdict.get("est_cost")) or 0.0
            row = outbox.get(d["idempotency_key"])
            if row is not None:
                u["outbox"].append(row)
            else:  # dispatch recorded without an outbox row: treat it from the decision alone
                u["outbox"].append({"idempotency_key": d["idempotency_key"], "created_tick": d["tick"],
                                    "actions": d["actions"], "status": d["status"], "http_status": None,
                                    "response": None})
        linked = {u["proposal_id"] for u in units.values() if u["proposal_id"] is not None}
        props = {int(p["id"]): dict(p) for p in self.conn.execute(
            "SELECT id, cycle_id, department, title, est_cost, expected_value, status FROM agent_proposals").fetchall()}
        # fallback: executed proposals whose decision row is missing -> outbox by key / intent
        for pid, p in props.items():
            if pid in linked or p["status"] != "executed":
                continue
            frag = f"-{p['cycle_id']}-{p['department']}-b"
            rows_ = [r for k, r in outbox.items()
                     if frag in k or str(r.get("intent") or "").startswith(f"[CEO approved #{pid}]")]
            if rows_:
                units[f"p{pid}"] = {"unit": f"p{pid}", "proposal_id": pid, "decision_ids": [], "outbox": rows_,
                                    "department": p["department"], "decision_tick": None, "est_cost": 0.0,
                                    "expected_value": None, "decision_actions": []}
        out = []
        for u in units.values():
            pid = u["proposal_id"]
            if pid is not None and pid in props:
                p = props[pid]
                u["department"] = p["department"] or u["department"]
                u["est_cost"] = _f(p["est_cost"]) or 0.0
                u["expected_value"] = _f(p["expected_value"])
                u["title"] = p["title"]
            statuses = {r.get("status") for r in u["outbox"]}
            if not statuses & set(SENT_OUTBOX + ("rejected",)):
                continue  # dry-run / stopped / duplicate: nothing reached the game
            ticks = [r.get("created_tick") for r in u["outbox"] if r.get("created_tick") is not None]
            u["dispatch_tick"] = int(min(ticks)) if ticks else (
                int(u["decision_tick"]) if u["decision_tick"] is not None else None)
            for r in u["outbox"]:
                if r.get("created_tick") is None:
                    r["created_tick"] = u["dispatch_tick"]
                acts = _loads(r.get("actions"), [])
                r["_actions"] = [a for a in acts if isinstance(a, dict)] if isinstance(acts, list) else []
            out.append(u)
        out.sort(key=lambda u: (u["dispatch_tick"] if u["dispatch_tick"] is not None else 1 << 30, u["unit"]))
        return out

    # ---------------------------------------------------------- matching
    def _graded(self) -> tuple[set, set, set]:
        units, keys, receipts = set(), set(), set()
        for r in self.conn.execute("SELECT unit, outbox_keys, receipts FROM agent_outcomes").fetchall():
            units.add(r["unit"])
            keys.update(_loads(r["outbox_keys"], []))
            receipts.update(tuple(x) for x in _loads(r["receipts"], []) if isinstance(x, list) and len(x) == 2)
        return units, keys, receipts

    def _epoch_at(self, ts: Optional[float], epochs: list[tuple[float, int]]) -> Optional[int]:
        """Stream epoch in force at wall-clock ``ts`` (latest epoch first seen at or before it)."""
        if ts is None or not epochs:
            return None
        cur = None
        for seen, ep in epochs:
            if seen <= ts:
                cur = ep
        return cur

    def _eligible(self, t0: int, created_at: Optional[float], epoch0: Optional[int], rc: dict) -> Optional[float]:
        """Delay (in ticks) of receipt ``rc`` after a dispatch, or None when it is outside the window.
        Same stream epoch: tick window.  After a re-epoch (the server tick can rewind) ticks are not
        comparable, so the wall clock decides (packet received_at vs outbox created_at)."""
        rx = rc.get("received_at")
        if created_at is not None and rx is not None and rx < created_at - CLOCK_SLACK_S:
            return None  # ingested before we even dispatched
        if epoch0 is None or rc["stream_epoch"] == epoch0 or created_at is None or rx is None:
            d = rc["tick"] - t0
            return float(d) if 0 <= d <= self.maturity_ticks else None
        d = (rx - created_at) / SECONDS_PER_TICK
        return max(0.0, d) if d <= self.maturity_ticks * WALL_WINDOW_FACTOR else None

    def _assign(self, units: list[dict], graded_keys: set, claimed: set, t_min: int) -> dict:
        """One-to-one (outbox key, action index) -> receipt row over all sent outbox rows near the window."""
        unit_tick = {}
        for u in units:
            for r in u["outbox"]:
                unit_tick[r["idempotency_key"]] = r.get("created_tick")
        epochs = [(float(r["first_seen_at"]), int(r["stream_epoch"])) for r in self.conn.execute(
            "SELECT stream_epoch, first_seen_at FROM epochs ORDER BY first_seen_at").fetchall()]
        pool = []
        for r in self.conn.execute("SELECT idempotency_key, created_tick, created_at, actions, status "
                                   "FROM outbox").fetchall():
            key = r["idempotency_key"]
            t = r["created_tick"] if r["created_tick"] is not None else unit_tick.get(key)
            if r["status"] not in SENT_OUTBOX or key in graded_keys or t is None or int(t) < t_min:
                continue
            acts = _loads(r["actions"], [])
            ca = _f(r["created_at"])
            pool.append((key, int(t), [a for a in acts if isinstance(a, dict)] if isinstance(acts, list) else [],
                         ca, self._epoch_at(ca, epochs)))
        known = {p[0] for p in pool}
        for u in units:  # decisions without an outbox row (defensive)
            for r in u["outbox"]:
                k = r["idempotency_key"]
                if (k not in known and k not in graded_keys and r.get("status") in SENT_OUTBOX
                        and r.get("created_tick") is not None and int(r["created_tick"]) >= t_min):
                    pool.append((k, int(r["created_tick"]), r["_actions"], None, None))
                    known.add(k)
        if not pool:
            return {}
        start = min(p[1] for p in pool)
        wall = [p[3] for p in pool if p[3] is not None]
        since = (min(wall) - CLOCK_SLACK_S) if wall else float("inf")
        receipts = [dict(r) for r in self.conn.execute(
            "SELECT r.stream_epoch, r.seq, r.tick, r.ok, r.summary, r.created_id, p.received_at "
            "FROM action_receipts r LEFT JOIN packets p ON p.stream_epoch=r.stream_epoch AND p.seq=r.seq "
            "WHERE r.tick >= ? OR p.received_at >= ? ORDER BY r.stream_epoch, r.seq", (start, since)).fetchall()
            if (r["stream_epoch"], r["seq"]) not in claimed]
        pairs = []
        for key, t0, actions, created_at, epoch0 in pool:
            for idx, a in enumerate(actions):
                for rc in receipts:
                    delay = self._eligible(t0, created_at, epoch0, rc)
                    if delay is None:
                        continue
                    sc = match_score(a, rc["summary"])
                    if sc:
                        pairs.append((-sc, delay, -t0, rc["stream_epoch"], rc["seq"], key, idx, rc))
        pairs.sort(key=lambda p: p[:5] + (p[5], p[6]))
        used_r, used_a, out = set(), set(), {}
        for p in pairs:
            rid, aid = (p[7]["stream_epoch"], p[7]["seq"]), (p[5], p[6])
            if rid in used_r or aid in used_a:
                continue
            used_r.add(rid)
            used_a.add(aid)
            out[aid] = p[7]
        return out

    # ------------------------------------------------------------ assets
    def _asset_state(self, asm_id: str) -> dict:
        r = self.conn.execute("SELECT tick, node_id, data FROM assembly_telemetry WHERE assembly_id=? "
                              "ORDER BY tick DESC, seq DESC LIMIT 1", (asm_id,)).fetchone()
        if r is None:
            return {"health": None, "node": None, "seen_tick": None, "status": "unknown"}
        d = _loads(r["data"], {}) or {}
        h = _f(d.get("health"))
        status = "unknown" if h is None else ("wreck" if h <= WRECK_HEALTH else "alive")
        return {"health": h, "node": r["node_id"] or d.get("node_id"), "seen_tick": r["tick"], "status": status}

    def _assets(self, ok_receipts: list[dict]) -> list[dict]:
        found: dict[str, dict] = {}
        for rc in ok_receipts:
            s = rc.get("summary") or ""
            for m in _BUILT_RE.finditer(s):
                found.setdefault(m.group(2), {"id": m.group(2), "label": m.group(1), "type": "assembly"})
            for m in _DEPLOYED_RE.finditer(s):
                found.setdefault(m.group(3), {"id": m.group(3), "label": m.group(2), "type": "assembly",
                                              "from_kit": m.group(1)})
            for m in _PACKED_RE.finditer(s):
                found.setdefault(m.group(2), {"id": m.group(2), "label": m.group(1), "type": "kit"})
            cid = str(rc.get("created_id") or "")
            if cid.startswith(("asm-", "kit-")) and cid not in found:
                found[cid] = {"id": cid, "label": None, "type": "assembly" if cid.startswith("asm-") else "kit"}
        # follow kits to the assemblies they were deployed as (by any later receipt)
        for kit in [a for a in list(found.values()) if a["type"] == "kit"]:
            rows = self.conn.execute("SELECT summary FROM action_receipts WHERE ok=1 AND summary LIKE ? "
                                     "ORDER BY tick LIMIT 5", (f"deployed kit {kit['id']} %",)).fetchall()
            for r in rows:
                m = _DEPLOYED_RE.search(r["summary"] or "")
                if m and m.group(3) not in found:
                    found[m.group(3)] = {"id": m.group(3), "label": m.group(2), "type": "assembly",
                                         "from_kit": kit["id"]}
                    kit["status"] = "deployed"
        out = []
        for a in found.values():
            if a["type"] == "assembly":
                a.update(self._asset_state(a["id"]))
            else:
                a.setdefault("status", "kit")
            a["revenue"] = None  # the game reports revenue per company, not per assembly
            out.append(a)
        return out

    # --------------------------------------------------------------- NEV
    def _company_id(self) -> Optional[str]:
        hello = self.store.get_meta("hello") or {}
        cid = hello.get("company_id") if isinstance(hello, dict) else None
        if cid:
            return cid
        r = self.conn.execute("SELECT data FROM state_snapshots WHERE kind='telemetry_compact' "
                              "ORDER BY id DESC LIMIT 1").fetchone()
        d = _loads(r["data"], {}) if r else {}
        return d.get("company_id") if isinstance(d, dict) else None

    def _nev_near(self, tick: int, before: bool, cid: Optional[str]) -> Optional[tuple[int, float]]:
        """(tick, NEV) of the latest sample at/before ``tick`` (or earliest after, when not ``before``)."""
        op, order = ("<=", "DESC") if before else (">", "ASC")
        best: Optional[tuple[int, float]] = None
        if cid:
            for r in self.conn.execute(f"SELECT tick, data FROM market_snapshots WHERE source='leaderboard' AND "
                                       f"tick {op} ? ORDER BY tick {order}, id {order} LIMIT 3", (tick,)).fetchall():
                data = _loads(r["data"], {})
                for row in (data.get("leaderboard") if isinstance(data, dict) else None) or []:
                    sc = (row or {}).get("score") or {}
                    if sc.get("company_id") == cid and _f(sc.get("net_economic_value")) is not None:
                        best = (int(r["tick"]), float(sc["net_economic_value"]))
                        break
                if best:
                    break
        for r in self.conn.execute(f"SELECT tick, data FROM state_snapshots WHERE kind='telemetry_compact' AND "
                                   f"tick {op} ? ORDER BY tick {order}, id {order} LIMIT 1", (tick,)).fetchall():
            data = _loads(r["data"], {})
            v = _f(((data.get("score") or {}) if isinstance(data, dict) else {}).get("net_economic_value"))
            if v is not None:
                cand = (int(r["tick"]), v)
                if best is None or (cand[0] > best[0] if before else cand[0] < best[0]):
                    best = cand
        return best

    def _nev_delta(self, t0: int, t1: int) -> tuple[Optional[float], Optional[float]]:
        """(raw NEV change over [t0, t1], change in excess of the pre-dispatch trend).  The trend is the
        NEV change over the previous window of the same length, scaled to the sampled span; without a
        pre-window sample the excess equals the raw change."""
        cid = self._company_id()
        a = self._nev_near(t0, True, cid) or self._nev_near(t0, False, cid)
        b = self._nev_near(t1, True, cid)
        if a is None or b is None or b[0] <= a[0]:
            return None, None
        raw = b[1] - a[1]
        pre = self._nev_near(t0 - (t1 - t0), True, cid)
        if pre is None or pre[0] >= a[0]:
            return raw, raw
        trend = (a[1] - pre[1]) * (b[0] - a[0]) / (a[0] - pre[0])
        return raw, raw - trend

    # ------------------------------------------------------------ grading
    def grade(self, tick: Optional[int] = None) -> list[dict]:
        now = self._now(tick)
        if now is None:
            return []
        units = self._units()
        graded_units, graded_keys, claimed = self._graded()
        todo = [u for u in units if u["unit"] not in graded_units and u["dispatch_tick"] is not None]
        if not todo:
            return []
        t_min = min(u["dispatch_tick"] for u in todo) - self.maturity_ticks
        assign = self._assign(units, graded_keys, claimed, t_min)
        sent_ticks = [u["dispatch_tick"] for u in units if u["dispatch_tick"] is not None]
        out = []
        for u in todo:
            if now - u["dispatch_tick"] < self.maturity_ticks:
                continue
            g = self._grade_unit(u, assign, sent_ticks, now)
            if self._persist(g):
                out.append(self._public(g))
        return out

    def _grade_unit(self, u: dict, assign: dict, sent_ticks: list[int], now: int) -> dict:
        t0 = u["dispatch_tick"]
        t1 = t0 + self.maturity_ticks
        kinds: list[str] = []
        failures: list[str] = []
        unconfirmed: list[str] = []
        ok_receipts: list[dict] = []
        claimed: list[list] = []
        explicit_fail = http_rejected = False
        n_actions = 0
        to_check: list[tuple[dict, str]] = []   # (action, outbox key) not explicitly failed
        for r in u["outbox"]:
            acts = r["_actions"]
            for a in acts:
                k = str(a.get("kind") or "?")
                if k not in kinds:
                    kinds.append(k)
            if r.get("status") == "rejected":
                explicit_fail = http_rejected = True
                resp = r.get("response")
                failures.append(f"dispatch rejected (HTTP {r.get('http_status')}): {str(resp or '')[:160]}")
                continue
            for idx, a in enumerate(acts):
                n_actions += 1
                rc = assign.get((r["idempotency_key"], idx))
                k = str(a.get("kind") or "?")
                if rc is None:
                    unconfirmed.append(k)
                    to_check.append((a, r["idempotency_key"]))
                    continue
                claimed.append([rc["stream_epoch"], rc["seq"]])
                if rc["ok"]:
                    ok_receipts.append(rc)
                    to_check.append((a, r["idempotency_key"]))
                else:
                    explicit_fail = True
                    failures.append(f"{k}: {str(rc['summary'] or '')[:200]}")
        for k in unconfirmed:
            failures.append(f"{k}: no receipt within {self.maturity_ticks} ticks")
        if ok_receipts:
            actual: Optional[float] = round(sum(parse_cash(rc["summary"]) for rc in ok_receipts), 2)
        elif claimed or http_rejected:
            actual = 0.0
        else:
            actual = None
        assets = self._assets(ok_receipts)
        effect, effect_notes = self._unit_effect(to_check, t0, t1, ok_receipts, assets)
        if effect == "not_achieved":
            failures.extend(f"effect not achieved: {n}" for n in effect_notes if n.startswith("NOT "))
        success = n_actions > 0 and not explicit_fail and not unconfirmed and effect != "not_achieved"
        nev, excess = self._nev_delta(t0, t1)
        concurrent = max(1, sum(1 for t in sent_ticks if t0 <= t < t1))
        realized = None if excess is None else round(excess / concurrent, 2)
        est, expected = u["est_cost"], u["expected_value"]

        overrun = False
        if actual is not None:
            overrun = actual > est * (1 + COST_OVERRUN_FRAC) if est > 0 else actual > ZERO_EST_SLACK_USD
        demerits, why = 0, []
        if overrun:
            demerits += 1
            why.append(f"cost overrun {actual / est:.2f}x" if est > 0 else f"cost overrun on $0 estimate")
        # NEV is a coarse, shared, noisy attribution: it grades only when the move vs trend is large
        nev_big = excess is not None and abs(excess) >= NEV_SIGNIFICANT_USD
        if (nev_big and expected is not None and expected > 0 and realized is not None
                and realized < VALUE_SHORTFALL * expected):
            demerits += 1
            why.append(f"value {realized / expected:.0%} of expected")
        elif nev_big and realized is not None and realized <= -NEV_SIGNIFICANT_USD:
            demerits += 1
            why.append(f"NEV share {realized:+,.0f} vs trend")
        asms = [a for a in assets if a["type"] == "assembly"]
        wrecks = [a for a in asms if a.get("status") == "wreck"]
        if wrecks:
            demerits += 2 if len(wrecks) == len(asms) else 1
            why.append(f"{len(wrecks)}/{len(asms)} created assemblies wrecked")
        if explicit_fail:
            letter = "F"
        elif unconfirmed or demerits >= 2 or effect == "not_achieved":
            letter = "C"   # an ok receipt whose intended effect never showed up is at most a C
        else:
            letter = "B" if demerits == 1 else "A"

        confirmed = n_actions - len(unconfirmed)
        parts = [f"{confirmed}/{n_actions} actions receipted",
                 f"effect {effect}" + (f" ({'; '.join(effect_notes)[:160]})" if effect_notes else "")]
        if actual is not None:
            parts.append(f"cash {_usd(actual)} vs est {_usd(est)}"
                         + (f" ({actual / est:.2f}x)" if est > 0 else ""))
        if nev is not None:
            parts.append(f"NEV {nev:+,.0f} over t{t0}-{t1}"
                         + (f" ({excess:+,.0f} vs trend)" if excess is not None and excess != nev else "")
                         + (f", 1/{concurrent} share" if concurrent > 1 else ""))
        if assets:
            parts.append("assets " + ", ".join(
                f"{a['id']}:{a.get('status')}" + (f" h{a['health']:.2f}" if _f(a.get("health")) is not None else "")
                for a in assets[:4]))
        if why:
            parts.append("; ".join(why))
        note = "; ".join(parts)[:400]
        out_keys = [r["idempotency_key"] for r in u["outbox"]]
        return {"unit": u["unit"], "proposal_id": u["proposal_id"], "decision_ids": u["decision_ids"],
                "department": u["department"], "dispatch_tick": t0, "graded_tick": now, "kinds": kinds,
                "est_cost": est, "actual_cost": actual, "expected_value": expected, "realized_value": realized,
                "nev_delta": nev, "success": success, "cost_overrun": overrun, "failure_reasons": failures,
                "assets": assets, "grade": letter, "effect": effect, "note": note, "outbox_keys": out_keys,
                "receipts": claimed}

    # ------------------------------------------------------------ effects
    def _asm_series(self, aid: str, lo: int, hi: int) -> list[tuple[int, dict]]:
        rows = self.conn.execute("SELECT tick, data FROM assembly_telemetry WHERE assembly_id=? AND tick BETWEEN ? "
                                 "AND ? ORDER BY tick, seq", (aid, lo, hi)).fetchall()
        return [(int(r["tick"]), _loads(r["data"], {}) or {}) for r in rows]

    def _prev_duty(self, aid: str, t0: int, key: str) -> float:
        """Last duty_cycle commanded for ``aid`` before this batch (sent outbox rows); 1.0 if none."""
        prev, best = 1.0, None
        for r in self.conn.execute("SELECT idempotency_key, created_tick, created_at, actions, status FROM outbox "
                                   "WHERE created_tick <= ? AND actions LIKE ?", (t0, f"%{aid}%")).fetchall():
            if r["idempotency_key"] == key or r["status"] not in SENT_OUTBOX:
                continue
            acts = _loads(r["actions"], [])
            for a in acts if isinstance(acts, list) else []:
                d = duty_of(a)
                if d is not None and a.get("assembly_id") == aid:
                    order = (int(r["created_tick"]), _f(r["created_at"]) or 0.0)
                    if best is None or order >= best:
                        best, prev = order, d
        return prev

    def _action_effect(self, a: dict, key: str, t0: int, t1: int, ok_receipts: list[dict],
                       assets: list[dict]) -> Optional[tuple[str, str]]:
        """(effect, detail) for the action kinds whose intended effect is observable; None otherwise."""
        kind = a.get("kind")
        aid = str(a.get("assembly_id") or "")
        if kind == "set_policy":
            duty = duty_of(a)
            if duty is None or not aid:
                return None
            prev = self._prev_duty(aid, t0, key)
            if duty >= prev - 1e-9:
                return None  # not a cut: no thermal effect is expected
            series = self._asm_series(aid, t0 - EFFECT_LOOKBACK_TICKS, t0 + EFFECT_TEMP_TICKS)
            before = [_f(d.get("bus_temp_k")) for t, d in series if t <= t0]
            after = [_f(d.get("bus_temp_k")) for t, d in series if t > t0]
            before = [x for x in before if x is not None]
            after = [x for x in after if x is not None]
            if not before or not after:
                return "unknown", f"{aid} duty {prev:g}->{duty:g}: no bus_temp_k around t{t0}"
            b, lo = before[-1], min(after)
            if b < THERMAL_EFFECT_MIN_K and lo > b - EFFECT_TEMP_DROP_K:
                return "unknown", f"{aid} duty {prev:g}->{duty:g}: bus already cool ({b:.1f} K)"
            detail = f"{aid} duty {prev:g}->{duty:g}: bus {b:.1f} K -> min {lo:.1f} K in {EFFECT_TEMP_TICKS} ticks"
            return ("achieved", detail) if lo <= b - EFFECT_TEMP_DROP_K else ("not_achieved", "NOT " + detail)
        if kind == "repair_assembly":
            if not aid:
                return None
            for rc in ok_receipts:
                s = (rc.get("summary") or "").lower()
                if "repair" in s and aid.lower() in s and ("restored" in s or "repaired" in s):
                    return "achieved", f"{aid} repair receipted: {s[:80]}"
            series = self._asm_series(aid, t0 - EFFECT_LOOKBACK_TICKS, t1)
            before = [_f(d.get("health")) for t, d in series if t <= t0]
            after = [_f(d.get("health")) for t, d in series if t > t0]
            before = [x for x in before if x is not None]
            after = [x for x in after if x is not None]
            if not before or not after:
                return "unknown", f"{aid} repair: no health telemetry around t{t0}"
            b, hi = before[-1], max(after)
            detail = f"{aid} health {b:.2f} -> max {hi:.2f}"
            return ("achieved", detail) if hi >= b + EFFECT_HEALTH_RISE else ("not_achieved", "NOT " + detail)
        if kind == "deploy_kit":
            kit = str(a.get("kit_id") or "")
            new = [x for x in assets if x.get("type") == "assembly" and (not kit or x.get("from_kit") in (kit, None))]
            if new:
                return "achieved", f"{kit or 'kit'} -> {new[0]['id']}"
            return "not_achieved", f"NOT {kit or 'kit'}: no deployed assembly within {self.maturity_ticks} ticks"
        if kind == "launch_transit":
            rows = self.conn.execute("SELECT tick, summary FROM action_receipts WHERE ok=1 AND tick BETWEEN ? AND ? "
                                     "AND (LOWER(summary) LIKE '%orbit achieved%' OR LOWER(summary) LIKE '%arrived%')",
                                     (t0, t1)).fetchall()
            for r in rows:
                s = (r["summary"] or "").lower()
                ids = {x.lower() for x in _ID_RE.findall(s) if x.lower().startswith("asm-")}
                if not ids or not aid or aid.lower() in ids:
                    return "achieved", f"t{r['tick']}: {(r['summary'] or '')[:70]}"
            if aid:
                ev = self.conn.execute("SELECT tick, message FROM events WHERE tick BETWEEN ? AND ? AND "
                                       "message LIKE ? AND LOWER(message) LIKE '%arrived%' LIMIT 1",
                                       (t0, t1, f"%{aid}%")).fetchone()
                if ev is not None:
                    return "achieved", f"t{ev['tick']}: {(ev['message'] or '')[:70]}"
            return "not_achieved", f"NOT {aid or 'launch'}: no ORBIT ACHIEVED / arrived within {self.maturity_ticks} ticks"
        return None

    def _unit_effect(self, to_check: list[tuple[dict, str]], t0: int, t1: int, ok_receipts: list[dict],
                     assets: list[dict]) -> tuple[str, list[str]]:
        """'not_achieved' if any checked action missed its effect, 'achieved' if some hit and none missed,
        'unknown' when no action had an observable effect (or telemetry was missing)."""
        results = []
        for a, key in to_check:
            try:
                r = self._action_effect(a, key, t0, t1, ok_receipts, assets)
            except Exception:
                log.debug("effect check failed for %s", a.get("kind"), exc_info=True)
                r = None
            if r is not None:
                results.append(r)
        effs = {e for e, _ in results}
        effect = "not_achieved" if "not_achieved" in effs else ("achieved" if "achieved" in effs else "unknown")
        notes = [d for e, d in results if e == effect] if results else []
        return effect, notes

    def _persist(self, g: dict) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO agent_outcomes(unit, proposal_id, decision_ids, department, dispatch_tick, "
            "graded_tick, kinds, est_cost, actual_cost, expected_value, realized_value, nev_delta, success, "
            "cost_overrun, failure_reasons, assets, grade, note, outbox_keys, receipts, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (g["unit"], g["proposal_id"], _j(g["decision_ids"]), g["department"], g["dispatch_tick"],
             g["graded_tick"], _j(g["kinds"]), g["est_cost"], g["actual_cost"], g["expected_value"],
             g["realized_value"], g["nev_delta"], int(bool(g["success"])), int(bool(g["cost_overrun"])),
             _j(g["failure_reasons"]), _j(g["assets"]), g["grade"], g["note"], _j(g["outbox_keys"]),
             _j(g["receipts"]), time.time()))
        return cur.rowcount > 0

    @staticmethod
    def _public(g: dict) -> dict:
        return {k: v for k, v in g.items() if k not in ("outbox_keys", "receipts")}

    def _row(self, r: Any) -> dict:
        return {"unit": r["unit"], "proposal_id": r["proposal_id"], "decision_ids": _loads(r["decision_ids"], []),
                "department": r["department"], "dispatch_tick": r["dispatch_tick"], "graded_tick": r["graded_tick"],
                "kinds": _loads(r["kinds"], []), "est_cost": r["est_cost"], "actual_cost": r["actual_cost"],
                "expected_value": r["expected_value"], "realized_value": r["realized_value"],
                "nev_delta": r["nev_delta"], "success": bool(r["success"]), "cost_overrun": bool(r["cost_overrun"]),
                "failure_reasons": _loads(r["failure_reasons"], []), "assets": _loads(r["assets"], []),
                "grade": r["grade"], "effect": self._effect_of(r["note"]), "note": r["note"]}

    @staticmethod
    def _effect_of(note: Any) -> str:
        m = _EFFECT_RE.search(note or "")
        return m.group(1) if m else "unknown"

    def outcomes(self, department: Optional[str] = None) -> list[dict]:
        if department is None:
            rows = self.conn.execute("SELECT * FROM agent_outcomes ORDER BY id").fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM agent_outcomes WHERE department=? ORDER BY id",
                                     (department,)).fetchall()
        return [self._row(r) for r in rows]

    def recent(self, limit: int = 8) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM agent_outcomes ORDER BY dispatch_tick DESC, id DESC LIMIT ?",
                                 (max(1, int(limit)),)).fetchall()
        return [self._row(r) for r in rows]

    def outcome(self, proposal_id: Optional[int] = None, decision_id: Optional[int] = None,
                tick: Optional[int] = None) -> dict:
        """The grade of one proposal (or routine decision), or why there is none yet."""
        if proposal_id is None and decision_id is None:
            return {"error": "give proposal_id (or decision_id for a routine batch)"}
        if proposal_id is not None:
            r = self.conn.execute("SELECT * FROM agent_outcomes WHERE proposal_id=? ORDER BY id DESC LIMIT 1",
                                  (int(proposal_id),)).fetchone()
            if r is not None:
                return self._row(r)
        for r in self.conn.execute("SELECT * FROM agent_outcomes WHERE proposal_id IS NULL").fetchall():
            if decision_id is not None and int(decision_id) in _loads(r["decision_ids"], []):
                return self._row(r)
        name = f"p{int(proposal_id)}" if proposal_id is not None else None
        for u in self._units():
            if u["unit"] == name or (decision_id is not None and int(decision_id) in u["decision_ids"]):
                due = None if u["dispatch_tick"] is None else u["dispatch_tick"] + self.maturity_ticks
                return {"proposal_id": u["proposal_id"], "decision_ids": u["decision_ids"], "status": "pending",
                        "dispatch_tick": u["dispatch_tick"], "gradable_at_tick": due, "now_tick": self._now(tick)}
        if proposal_id is not None:
            p = self.conn.execute("SELECT status, status_note FROM agent_proposals WHERE id=?",
                                  (int(proposal_id),)).fetchone()
            if p is not None:
                return {"proposal_id": int(proposal_id), "status": "not_graded",
                        "reason": f"proposal status '{p['status']}' {p['status_note'] or ''}".strip()
                        + " (only dispatched, non-dry-run batches are graded)"}
        return {"proposal_id": proposal_id, "decision_id": decision_id, "status": "unknown",
                "reason": "no such proposal/decision"}

    # -------------------------------------------------------- calibration
    def calibration(self) -> dict[str, dict]:
        by: dict[str, list[Any]] = {}
        for r in self.conn.execute("SELECT department, success, est_cost, actual_cost, expected_value, "
                                   "realized_value, grade FROM agent_outcomes").fetchall():
            by.setdefault(r["department"], []).append(r)
        decisions: dict[str, list[int]] = {}
        for r in self.conn.execute("SELECT cycle_id, status FROM agent_decisions").fetchall():
            d = decisions.setdefault(_dept_of(r["cycle_id"]), [0, 0])
            d[0] += 1
            if r["status"] in REJECTED_DECISIONS:
                d[1] += 1
        out: dict[str, dict] = {}
        depts = list(DEPT_KEYS) + sorted((set(by) | set(decisions)) - set(DEPT_KEYS))
        for dept in depts:
            rows = by.get(dept, [])
            n = len(rows)
            s = sum(1 for r in rows if r["success"])
            cost_ratios = [r["actual_cost"] / r["est_cost"] for r in rows
                           if _f(r["est_cost"]) and r["est_cost"] > 0 and _f(r["actual_cost"]) and r["actual_cost"] > 0]
            val_ratios = [r["realized_value"] / r["expected_value"] for r in rows
                          if _f(r["expected_value"]) and r["expected_value"] > 0 and _f(r["realized_value"]) is not None]
            ca = statistics.median(cost_ratios) if cost_ratios else None
            vr = statistics.median(val_ratios) if val_ratios else None
            tot, rej = decisions.get(dept, [0, 0])
            rr = rej / tot if tot else None
            gpa = sum(GRADE_POINTS.get(r["grade"], 0.0) for r in rows) / n if n else None
            cost_score = 1.0 if ca is None else 1.0 - min(1.0, abs(math.log2(ca)))
            value_score = 1.0 if vr is None else min(1.0, max(0.0, vr))
            acceptance = 1.0 if rr is None else 1.0 - rr
            trust = ((s + 1) / (n + 2)) * (0.5 + 0.5 * cost_score) \
                * (1.0 - VALUE_WEIGHT + VALUE_WEIGHT * value_score) \
                * (0.5 + 0.5 * acceptance)
            out[dept] = {"n": n, "success_rate": s / n if n else None, "cost_accuracy": ca,
                         "value_realization": vr, "rejection_rate": rr, "decisions": tot, "avg_grade": gpa,
                         "trust": round(min(1.0, max(0.0, trust)), 6)}
        return out

    # ------------------------------------------------------------ lessons
    def _candidates(self, tick: Optional[int]) -> list[dict]:
        cands: list[dict] = []
        for rule in (self._rule_asset_deaths, self._rule_repeated_failures, self._rule_rejections,
                     self._rule_duty_conflicts, self._rule_refiles, self._rule_cost_overruns,
                     self._rule_scrubs, self._rule_low_trust):
            try:
                cands.extend(rule(tick))
            except Exception:
                log.exception("lesson rule %s failed", rule.__name__)
        return cands

    def _rule_asset_deaths(self, tick: Optional[int]) -> list[dict]:
        try:
            dead = self.conn.execute(
                "SELECT assembly_id, MIN(tick) AS t FROM assembly_telemetry "
                "WHERE CAST(json_extract(data, '$.health') AS REAL) <= ? GROUP BY assembly_id",
                (WRECK_HEALTH,)).fetchall()
            dead = [(r["assembly_id"], int(r["t"])) for r in dead]
        except Exception:  # sqlite without JSON1: parse in Python
            dead_map: dict[str, int] = {}
            for r in self.conn.execute("SELECT assembly_id, tick, data FROM assembly_telemetry").fetchall():
                h = _f((_loads(r["data"], {}) or {}).get("health"))
                if h is not None and h <= WRECK_HEALTH:
                    dead_map[r["assembly_id"]] = min(int(r["tick"]), dead_map.get(r["assembly_id"], 1 << 30))
            dead = sorted(dead_map.items())
        groups: dict[tuple, list[dict]] = {}
        for aid, td in dead:
            first = self.conn.execute("SELECT MIN(tick) AS t FROM assembly_telemetry WHERE assembly_id=?",
                                      (aid,)).fetchone()["t"]
            row = self.conn.execute("SELECT node_id, data FROM assembly_telemetry WHERE assembly_id=? AND tick=? "
                                    "ORDER BY seq LIMIT 1", (aid, td)).fetchone()
            d = _loads(row["data"], {}) if row else {}
            series = []
            for sr in self.conn.execute("SELECT tick, data FROM assembly_telemetry WHERE assembly_id=? AND tick<=? "
                                        "ORDER BY tick DESC, seq DESC LIMIT 400", (aid, td)).fetchall():
                sd = _loads(sr["data"], {}) or {}
                series.append({"tick": sr["tick"], "health": sd.get("health")})
            wear = asset_metrics(list(reversed(series))).get("wear_per_tick")  # since the last repair
            node = (row["node_id"] if row else None) or d.get("node_id") or "unknown"
            cause = self._death_cause(aid, td)
            groups.setdefault((node, cause), []).append(
                {"id": aid, "label": d.get("label") or aid, "first": int(first), "death": td,
                 "ttd": td - int(first), "temp": _f(d.get("bus_temp_k")), "wear": wear or None})
        out = []
        for (node, cause), items in groups.items():
            items.sort(key=lambda x: x["death"])
            n = len(items)
            ttds = sorted(x["ttd"] for x in items)
            ttd = f"{ttds[0]}" if ttds[0] == ttds[-1] else f"{ttds[0]}-{ttds[-1]}"
            wears = [x["wear"] for x in items if x["wear"] is not None]
            temps = [x["temp"] for x in items if x["temp"] is not None]
            labels = ", ".join(f"{x['label']} ({x['id']})" for x in items[:6]) + (" ..." if n > 6 else "")
            text = (f"{n} assembl{'y' if n == 1 else 'ies'} died (health <= 5%) at {node} from {cause}: {labels}; "
                    f"{ttd} ticks from first telemetry to death"
                    + (f", ~{statistics.mean(wears):.1%} health/tick since last repair" if wears else "")
                    + (f", bus up to {max(temps):.0f} K" if temps else "")
                    + f". Do not put more hardware at {node} without a fix for {cause}.")
            slug = re.sub(r"[^a-z0-9]+", "_", cause.lower()).strip("_")
            key = f"death:{node}:{slug}"
            out.append({"rule": "asset_death", "key": key, "text": text, "weight": n, "priority": 0,
                        "evidence": f"[auto:{key}] assembly_telemetry death ticks {items[0]['death']}-"
                                    f"{items[-1]['death']}: " + ", ".join(x["id"] for x in items[:10])})
        return out

    def _death_cause(self, aid: str, td: int) -> str:
        rows = self.conn.execute("SELECT message FROM events WHERE tick BETWEEN ? AND ? AND message LIKE ?",
                                 (td - 3, td + 3, f"%{aid}%")).fetchall()
        msgs = " ".join(str(r["message"] or "") for r in rows).lower()
        if "thermal runaway" in msgs or "avionics fried" in msgs:
            return "thermal runaway (>395 K)"
        if "collision" in msgs or "shattered" in msgs or "debris strike" in msgs:
            return "debris collision"
        return "wear-out"

    def _rule_repeated_failures(self, tick: Optional[int]) -> list[dict]:
        groups: dict[tuple, list[Any]] = {}
        for r in self.conn.execute("SELECT tick, summary FROM action_receipts WHERE ok=0 ORDER BY tick").fetchall():
            s = r["summary"] or ""
            if not s or "scrub" in s.lower():
                continue
            groups.setdefault((infer_kind(s), normalize_error(s)), []).append(r)
        out = []
        for (kind, norm), rows in groups.items():
            if len(rows) < REPEAT_MIN:
                continue
            a, b = rows[0]["tick"], rows[-1]["tick"]
            ex = str(rows[-1]["summary"])[:220]
            key = f"repfail:{kind}:{hashlib.sha1(norm.encode()).hexdigest()[:10]}"
            text = (f"{kind} failed {len(rows)}x with the same error (ticks {a}-{b}): \"{ex}\". "
                    f"Fix that precondition before retrying; repeating it wastes actions.")
            out.append({"rule": "repeated_failure", "key": key, "text": text, "weight": len(rows), "priority": 1,
                        "core": ex, "evidence": f"[auto:{key}] action_receipts ok=0 ticks {a}-{b}, {len(rows)}x"})
        return out

    @staticmethod
    def _cycle_tick(cycle_id: Any) -> Optional[int]:
        m = _CYCLE_TICK_RE.search(str(cycle_id or ""))
        return int(m.group(1)) if m else None

    def _rejections(self) -> list[dict]:
        """Every gate/safety rejection: rejected proposals (status_note) plus rejected decisions (verdict
        reasons) that are not just the decision row of an already-counted rejected proposal."""
        out: list[dict] = []
        rejected_pids = set()
        for r in self.conn.execute("SELECT id, cycle_id, department, title, status, status_note FROM agent_proposals "
                                   "WHERE status IN ('gate_rejected', 'safety_rejected', 'rejected') "
                                   "ORDER BY id").fetchall():
            note = (r["status_note"] or "").strip()
            if not note or note.startswith("dispatch="):
                continue  # 'rejected' at dispatch over HTTP: graded as F, not a gate decision
            rejected_pids.add(int(r["id"]))
            out.append({"ref": f"P{r['id']}", "dept": r["department"], "tick": self._cycle_tick(r["cycle_id"]),
                        "source": r["status"], "reason": note})
        for r in self.conn.execute("SELECT id, cycle_id, tick, verdict, rationale, status FROM agent_decisions "
                                   "WHERE status IN ('rejected_by_gate', 'rejected_by_safety') ORDER BY id").fetchall():
            m = _APPROVED_RE.match(r["rationale"] or "")
            if m and int(m.group(1)) in rejected_pids:
                continue
            v = _loads(r["verdict"], {})
            reasons = v.get("reasons") if isinstance(v, dict) else None
            for reason in (reasons if isinstance(reasons, list) else [])[:3]:
                if reason:
                    out.append({"ref": f"d{r['id']}", "dept": _dept_of(r["cycle_id"]), "tick": r["tick"],
                                "source": r["status"], "reason": str(reason)})
        return out

    def _rule_rejections(self, tick: Optional[int]) -> list[dict]:
        groups: dict[str, list[dict]] = {}
        for x in self._rejections():
            groups.setdefault(normalize_reason(x["reason"]), []).append(x)
        out = []
        for norm, xs in groups.items():
            if len(xs) < REJECT_MIN:
                continue
            ticks = sorted(t for t in (x["tick"] for x in xs) if t is not None)
            span = f" (ticks {ticks[0]}-{ticks[-1]})" if ticks else ""
            depts = sorted({x["dept"] for x in xs if x["dept"]})
            refs = ", ".join(x["ref"] for x in xs[:8]) + (" ..." if len(xs) > 8 else "")
            ex = xs[-1]["reason"][:200]
            low = norm.lower()
            if "cap" in low and ("hour" in low or "cycle" in low or "day" in low):
                fix = "Check remaining cap headroom before proposing: split the spend or wait for the cap window."
            elif "duplicate" in low:
                fix = "Check the outbox/recent proposals for an identical batch before filing."
            elif "preflight" in low:
                fix = "Satisfy the preflight condition (fuel, binding, weather) in the same or an earlier batch."
            else:
                fix = "Fix that precondition before filing again; the gate will keep refusing it."
            key = f"reject:{hashlib.sha1(norm.encode()).hexdigest()[:10]}"
            text = (f"{len(xs)} proposals/batches from {', '.join(depts) or '?'} were rejected for the same reason"
                    f"{span}: \"{ex}\". {fix}")
            out.append({"rule": "rejection", "key": key, "text": text, "weight": len(xs), "priority": 1,
                        "core": ex, "evidence": f"[auto:{key}] agent_proposals/agent_decisions rejected "
                                                f"{len(xs)}x{span}: {refs}"})
        return out

    def _duty_commands(self) -> dict[str, list[dict]]:
        by: dict[str, list[dict]] = {}
        rows = self.conn.execute("SELECT idempotency_key, created_tick, created_at, intent, actions, status FROM outbox "
                                 "WHERE actions LIKE '%duty_cycle%' ORDER BY created_tick, created_at").fetchall()
        for r in rows:
            if r["status"] not in SENT_OUTBOX or r["created_tick"] is None:
                continue
            acts = _loads(r["actions"], [])
            for a in acts if isinstance(acts, list) else []:
                d = duty_of(a)
                aid = a.get("assembly_id") if isinstance(a, dict) else None
                if d is not None and aid:
                    by.setdefault(str(aid), []).append({"tick": int(r["created_tick"]), "duty": d,
                                                        "source": source_of(r["idempotency_key"], r["intent"] or "")})
        return by

    def _rule_duty_conflicts(self, tick: Optional[int]) -> list[dict]:
        out = []
        for aid, cmds in self._duty_commands().items():
            flips, sources, flip_ticks = 0, set(), []
            prev = prev_dir = None
            for c in cmds:
                if prev is not None and abs(c["duty"] - prev["duty"]) > 1e-9:
                    d = 1 if c["duty"] > prev["duty"] else -1
                    if prev_dir is not None and d != prev_dir and c["tick"] - prev["tick"] <= DUTY_FLIP_WINDOW:
                        flips += 1
                        sources.update((prev["source"], c["source"]))
                        flip_ticks.append(c["tick"])
                    prev_dir = d
                prev = c  # a re-sent identical setting just moves the reference tick forward
            if flips < DUTY_FLIP_MIN:
                continue
            lab = self.conn.execute("SELECT data FROM assembly_telemetry WHERE assembly_id=? ORDER BY tick DESC "
                                    "LIMIT 1", (aid,)).fetchone()
            label = (_loads(lab["data"], {}) or {}).get("label") if lab else None
            seq = "->".join(f"{c['duty']:g}" for c in cmds[:14]) + ("..." if len(cmds) > 14 else "")
            all_src = sorted({c["source"] for c in cmds})
            key = f"dutyflip:{aid}"
            text = (f"{label + ' (' + aid + ')' if label else aid} got {len(cmds)} set_policy duty_cycle commands "
                    f"with {flips} direction reversals each within {DUTY_FLIP_WINDOW} ticks of the previous command "
                    f"(ticks {cmds[0]['tick']}-{cmds[-1]['tick']}, duty {seq}) from {len(all_src)} sources "
                    f"({', '.join(all_src)}). One controller per assembly: hold a duty setting at least "
                    f"{EFFECT_TEMP_TICKS} ticks and read bus_temp_k before changing it again.")
            out.append({"rule": "duty_conflict", "key": key, "text": text, "weight": flips, "priority": 1,
                        "evidence": f"[auto:{key}] outbox set_policy {aid}: {flips} reversals at ticks "
                                    + ", ".join(str(t) for t in flip_ticks[:10])
                                    + f"; sources in reversals: {', '.join(sorted(sources))}"})
        return out

    def _rule_refiles(self, tick: Optional[int]) -> list[dict]:
        clusters: list[dict] = []
        for r in self.conn.execute("SELECT id, cycle_id, department, title, status, status_note FROM agent_proposals "
                                   "ORDER BY id").fetchall():
            norm = _norm_title(r["title"])
            if not norm:
                continue
            for c in clusters:
                short, long_ = sorted((c["norm"], norm), key=len)
                same = (len(short) >= 20 and long_.startswith(short)) or \
                    difflib.SequenceMatcher(None, c["norm"], norm).ratio() >= REFILE_SIMILARITY
                if c["dept"] == r["department"] and same:
                    c["rows"].append(r)
                    break
            else:
                clusters.append({"norm": norm, "dept": r["department"], "rows": [r]})
        out = []
        for c in clusters:
            rows = c["rows"]
            if len(rows) < REFILE_MIN:
                continue
            refs = ", ".join(f"#{r['id']} {r['status']}" for r in rows[:8])
            notes = [normalize_reason(r["status_note"]) for r in rows if r["status"].endswith("rejected")
                     and r["status_note"]]
            common = max(set(notes), key=notes.count) if notes else None
            common_ex = next((r["status_note"] for r in rows if r["status_note"]
                              and normalize_reason(r["status_note"]) == common), None) if common else None
            ticks = [t for t in (self._cycle_tick(r["cycle_id"]) for r in rows) if t is not None]
            span = f" (ticks {min(ticks)}-{max(ticks)})" if ticks else ""
            key = f"refile:{hashlib.sha1((c['dept'] + c['norm']).encode()).hexdigest()[:10]}"
            ex = str(rows[0]["title"])[:140]
            text = (f"{c['dept']} filed the same proposal {len(rows)}x{span}: \"{ex}\" ({refs})"
                    + (f"; most common rejection: \"{common_ex[:120]}\"" if common_ex else "")
                    + ". Clear the blocker (or wait for it to clear) before re-filing; identical re-files waste "
                      "cycles and gate reviews.")
            out.append({"rule": "refile", "key": key, "text": text, "weight": len(rows), "priority": 2,
                        "core": ex, "evidence": f"[auto:{key}] agent_proposals {', '.join('#' + str(r['id']) for r in rows[:10])}"})
        return out

    def _rule_cost_overruns(self, tick: Optional[int]) -> list[dict]:
        groups: dict[tuple, list[Any]] = {}
        for r in self.conn.execute("SELECT * FROM agent_outcomes WHERE cost_overrun=1 ORDER BY id").fetchall():
            kinds = _loads(r["kinds"], []) or ["?"]
            groups.setdefault((r["department"], kinds[0]), []).append(r)
        out = []
        for (dept, kind), rows in groups.items():
            est = sum(_f(r["est_cost"]) or 0.0 for r in rows)
            act = sum(_f(r["actual_cost"]) or 0.0 for r in rows)
            ratio = f" ({act / est:.2f}x)" if est > 0 else ""
            refs = ", ".join(f"#{r['proposal_id']}" if r["proposal_id"] is not None else r["unit"] for r in rows[:5])
            key = f"overrun:{dept}:{kind}"
            text = (f"{dept} cost estimates for {kind} ran low: actual {_usd(act)} vs estimated {_usd(est)}{ratio} "
                    f"on {refs}. Add margin or re-check prices/blueprint cost before approving.")
            out.append({"rule": "cost_overrun", "key": key, "text": text, "weight": len(rows), "priority": 2,
                        "evidence": f"[auto:{key}] agent_outcomes dispatch ticks "
                                    f"{rows[0]['dispatch_tick']}-{rows[-1]['dispatch_tick']}"})
        return out

    def _rule_scrubs(self, tick: Optional[int]) -> list[dict]:
        groups: dict[str, list[Any]] = {}
        for r in self.conn.execute("SELECT tick, summary FROM action_receipts WHERE ok=0 AND "
                                   "LOWER(summary) LIKE '%scrub%' ORDER BY tick").fetchall():
            m = _ATNODE_RE.search(r["summary"] or "")
            groups.setdefault(m.group(1) if m else "unknown", []).append(r)
        out = []
        for port, rows in groups.items():
            last = str(rows[-1]["summary"])
            ws = re.search(r"wind_shear=([\d.]+)", last)
            eta = re.search(r"next_clear_eta=(\d+)", last)
            detail = ", ".join(x for x in (f"wind shear {ws.group(1)} m/s" if ws else "",
                                           f"clear again in {eta.group(1)} ticks" if eta else "") if x)
            key = f"scrub:{port}"
            text = (f"Launch from {port} was weather-scrubbed {len(rows)}x (last tick {rows[-1]['tick']}"
                    + (f": {detail}" if detail else "") + "). Check home_weather clearance and next_clear_eta "
                    "before launch_transit, or rail-transfer to a clear spaceport.")
            out.append({"rule": "launch_scrub", "key": key, "text": text, "weight": len(rows), "priority": 3,
                        "evidence": f"[auto:{key}] action_receipts scrub ticks "
                                    + ", ".join(str(r["tick"]) for r in rows[:8])})
        return out

    def _rule_low_trust(self, tick: Optional[int]) -> list[dict]:
        out = []
        for dept, c in self.calibration().items():
            if c["n"] < LOW_TRUST_MIN_N or c["trust"] >= LOW_TRUST:
                continue
            key = f"lowtrust:{dept}"
            sr = c["success_rate"]
            text = (f"{dept} has low trust {c['trust']:.2f}: {c['n']} graded batches, "
                    f"{sr:.0%} fully succeeded"
                    + (f", cost x{c['cost_accuracy']:.2f} of estimate" if c["cost_accuracy"] is not None else "")
                    + (f", {c['rejection_rate']:.0%} gate/safety rejections" if c["rejection_rate"] else "")
                    + f". Require measured evidence and a smaller pilot before approving {dept} proposals.")
            out.append({"rule": "low_trust", "key": key, "text": text, "weight": c["n"], "priority": 4,
                        "evidence": f"[auto:{key}] agent_outcomes n={c['n']}"
                                    + (f" at tick {tick}" if tick is not None else "")})
        return out

    def mine_lessons(self, tick: Optional[int] = None, max_new: int = 3) -> list[dict]:
        """Add up to ``max_new`` new lessons (deduped); retire contradicted auto-lessons.  Returns what was
        added; what was retired is in ``self.last_retired``."""
        now = self._now(tick)
        try:
            self.grade(now)
        except Exception:
            log.exception("grading before lesson mining failed")
        cands = sorted(self._candidates(now), key=lambda c: (c["priority"], -c["weight"], c["key"]))
        all_rows = self.conn.execute("SELECT id, text, evidence, active FROM agent_lessons").fetchall()
        known_keys = {m.group(1) for r in all_rows for m in _AUTO_KEY_RE.finditer(r["evidence"] or "")}
        # (rule prefix of an auto-lesson or None for a manual one, text) of every active lesson
        active: list[tuple[Optional[str], str]] = []
        for r in all_rows:
            if r["active"]:
                m = _AUTO_KEY_RE.search(r["evidence"] or "")
                active.append((m.group(1).split(":", 1)[0] if m else None, r["text"]))
        added: list[dict] = []
        for c in cands:
            if len(added) >= max(0, int(max_new)):
                break
            if c["key"] in known_keys:
                continue
            prefix = c["key"].split(":", 1)[0]
            probes = [c["text"]] + ([c["core"]] if c.get("core") else [])
            # same-rule auto-lessons share a template (text similarity is meaningless there); their exact
            # duplicates are caught by the [auto:key] check above
            if any(similarity(p, t) > SIMILARITY for p in probes for pre, t in active if pre != prefix):
                continue
            lid = self.memory.add_lesson(c["text"][:600], c["evidence"][:600], now)
            known_keys.add(c["key"])
            active.append((prefix, c["text"]))
            added.append({"lesson_id": lid, "rule": c["rule"], "key": c["key"], "text": c["text"][:600],
                          "evidence": c["evidence"][:600]})
        self.last_retired = self._retire(now)
        return added

    def _retire(self, now: Optional[int]) -> list[dict]:
        """Clear contradiction rules, auto-lessons only:
        * repeated_failure: >= 3 later ok receipts of the same kind and no recurrence of the error since
          the lesson was written -> the precondition was fixed;
        * low_trust: the department's trust recovered to >= 0.6 (n >= 3)."""
        retired: list[dict] = []
        cal = None
        for les in self.memory.lessons():
            m = _AUTO_KEY_RE.search(les.evidence or "")
            if not m or les.created_tick is None:
                continue
            key = m.group(1)
            reason = None
            if key.startswith("repfail:"):
                _, kind, h = key.split(":", 2)
                rows = self.conn.execute("SELECT ok, summary FROM action_receipts WHERE tick > ?",
                                         (int(les.created_tick),)).fetchall()
                recur = any(not r["ok"] and hashlib.sha1(normalize_error(r["summary"] or "").encode())
                            .hexdigest()[:10] == h for r in rows)
                oks = sum(1 for r in rows if r["ok"] and infer_kind(r["summary"] or "") == kind)
                if not recur and oks >= RETIRE_SUCCESSES:
                    reason = f"{oks} successful {kind} receipts since tick {les.created_tick}, error not repeated"
            elif key.startswith("lowtrust:"):
                cal = cal if cal is not None else self.calibration()
                c = cal.get(key.split(":", 1)[1]) or {}
                if c.get("n", 0) >= LOW_TRUST_MIN_N and c.get("trust", 0.0) >= TRUST_RECOVERED:
                    reason = f"trust recovered to {c['trust']:.2f}"
            if reason and self.memory.retire_lesson(les.id):
                retired.append({"lesson_id": les.id, "key": key, "reason": reason})
        return retired

    # ------------------------------------------------------------ digest
    def track_record_text(self, limit: int = 8) -> str:
        cal = self.calibration()
        head = [f"TRACK RECORD (batches graded {self.maturity_ticks} ticks after dispatch; trust 0-1, "
                f"0.5 = no history):"]
        rows = [(d, c) for d, c in cal.items() if c["n"] or c["decisions"]]
        rows.sort(key=lambda x: (-x[1]["n"], x[0]))
        for d, c in rows:
            bits = [f"trust {c['trust']:.2f}", f"{c['n']} graded"]
            if c["success_rate"] is not None:
                bits.append(f"ok {c['success_rate']:.0%}")
            if c["cost_accuracy"] is not None:
                bits.append(f"cost x{c['cost_accuracy']:.2f}")
            if c["value_realization"] is not None:
                bits.append(f"value x{c['value_realization']:.2f}")
            if c["rejection_rate"] is not None:
                bits.append(f"rejected {c['rejection_rate']:.0%}")
            if c["avg_grade"] is not None:
                bits.append(f"GPA {c['avg_grade']:.1f}")
            head.append(f"- {d}: " + ", ".join(bits))
        if not rows:
            head.append("- no graded decisions yet")
        recent = self.recent(limit)
        tail = ["Latest graded:"] if recent else []
        for g in recent:
            ref = f"#{g['proposal_id']}" if g["proposal_id"] is not None else g["unit"]
            detail = g["failure_reasons"][0] if g["failure_reasons"] else g["note"]
            line = (f"- {g['grade']} {ref} {g['department']} {'+'.join(g['kinds'][:3])} t{g['dispatch_tick']}: "
                    f"est {_usd(g['est_cost'])} actual {_usd(g['actual_cost'])}; {detail}")
            tail.append(line[:170])
        text = "\n".join(head)
        if len(text) > MAX_TRACK_CHARS:
            return text[:MAX_TRACK_CHARS - 3] + "..."
        for line in tail:
            if len(text) + 1 + len(line) > MAX_TRACK_CHARS:
                break
            text += "\n" + line
        return text


# ------------------------------------------------------------------- tools
def _opt_int(args: dict, key: str) -> Optional[int]:
    v = args.get(key)
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise ValueError(f"{key} must be an integer")
    if isinstance(v, str):
        v = v.strip().lstrip("#pd")
    return int(v)


def learning_tools(loop: LearningLoop) -> list[ToolSpec]:
    def refresh() -> None:
        try:
            loop.grade()
        except Exception as e:  # the read below reports the failure as data
            log.warning("grading inside a learning tool failed: %s", e)

    def track_record(args: dict) -> Any:
        refresh()
        try:
            limit = _opt_int(args, "limit") or 8
        except (TypeError, ValueError):
            limit = 8
        limit = max(1, min(30, limit))
        return {"calibration": loop.calibration(), "recent": loop.recent(limit),
                "maturity_ticks": loop.maturity_ticks,
                "trust_formula": "(successes+1)/(n+2) x (0.5+0.5*cost_score) x (0.75+0.25*value_score) "
                                 "x (0.5+0.5*(1-rejection_rate)); unknown parts score 1"}

    def outcome(args: dict) -> Any:
        refresh()
        pid, did = _opt_int(args, "proposal_id"), _opt_int(args, "decision_id")
        return loop.outcome(pid, did)

    return [
        ToolSpec("get_track_record",
                 "How well past decisions actually worked: per department trust (0-1), success rate, cost accuracy "
                 "(actual/estimated cash), value realization (NEV share/expected), gate rejection rate and grade "
                 "average, plus the latest graded batches (A/B/C/F with failure reasons and created assets). "
                 f"Batches are graded {loop.maturity_ticks} ticks after dispatch.",
                 _schema({"limit": {"type": "integer", "minimum": 1, "maximum": 30,
                                    "description": "recent graded batches to list (default 8)"}}),
                 _wrap(track_record)),
        ToolSpec("get_outcome",
                 "Graded outcome of one proposal (receipts, real cash spent, assets created and their health, "
                 "grade), or when it becomes gradable. Use decision_id for a routine batch without a proposal.",
                 _schema({"proposal_id": {"type": "integer"}, "decision_id": {"type": "integer"}}),
                 _wrap(outcome)),
    ]
