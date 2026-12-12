# Autonomous Economic Agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Claude Opus 5.5 planner that plays the Space Race economy for team Starbound on its own, with every action priced and checked by a code-side policy gate.

**Architecture:** New package `groundseg/agent/`. The existing ingestor keeps filling SQLite. A runner loop does deterministic reflexes every tick and starts a planner cycle every 20 ticks or on triggers. Each cycle is a fresh, self-hosted manual Messages-API tool loop. Every `submit_actions` call is validated against `/v1/schema`, priced, checked by the gate, then dispatched through the idempotent outbox (dry-run by default).

**Tech Stack:** Python 3.11+ (machine has 3.14), stdlib `sqlite3`/`urllib`, `anthropic` Python SDK 1.x, `websockets` (existing), stdlib `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-12-autonomous-economic-agent-design.md`

## Global Constraints

- Model `claude-opus-5-5`; `thinking={"type": "adaptive"}`; `output_config={"effort": "high"}`; streaming with `.get_final_message()`; `max_tokens=64000`; `betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"` on `client.beta.messages.stream`.
- Opus 5.5 prices for LLM accounting, $ per million tokens: input 4.00, output 20.00, cache read 0.20, cache write 5.00.
- Gate defaults: reserve floor $500,000; $300,000 per cycle; $600,000 per rolling 3,600 s; test-stand budget $5,000; `draw_credit` blocked; pilot rule min 10 ticks; LLM cap $150; kill switch file `data/STOP`.
- Cadence 20 ticks; ≤25 tool round-trips per cycle; ≤64 actions per batch; compact telemetry pulled at most once per 9 ticks.
- No secrets in prompts, logs, journal or test fixtures. Read `ANTHROPIC_API_KEY` from env or `.env` (gitignored), never print it.
- Tests are offline: fake Anthropic client and fake game client. No task runs anything against the live server and no task passes `--live`.
- Do not modify `groundseg/ingestor.py`. Do not commit (the user has not asked for commits).
- Run tests with `.venv/bin/python -m unittest discover -s tests -t .`

## Review Focus

1. Claude sends a malformed action (unknown kind, missing required field, >64 actions, non-dict) → batch rejected with a readable reason returned as an `is_error` tool result; no crash. *(Task 1 test `test_validate_rejects_malformed`; Task 4 test `test_malformed_tool_input_returns_error`)*
2. Anthropic error, `refusal` or `max_tokens` mid-cycle → cycle ends cleanly, the error goes to the journal, the runner keeps ticking. *(Task 4 test `test_api_error_ends_cycle_cleanly`)*
3. `get_state` called many times in one cycle → served from cache, at most one compact telemetry pull per 9 ticks. *(Task 3 test `test_snapshot_respects_quota`)*
4. Process restarts after dispatching → the same batch is never sent twice (idempotency key = `f"{cycle_id}-b{batch_index}"`, outbox dedup). *(Task 5 test `test_dispatch_is_idempotent`)*
5. Cash unknown (no pulse yet) or `data/STOP` present → every action that costs money is rejected, and with STOP nothing at all is dispatched, reflexes included. *(Task 1 tests `test_unknown_cash_rejects_spend`, `test_stop_file_blocks_everything`; Task 5 test `test_stop_file_blocks_reflex`)*

---

## Wave plan (for parallel execution)

- **Wave 1 (parallel):** Task 0 first (2 minutes, environment), then Tasks 1, 2, 3, 4 at the same time. They touch disjoint files and code against the Interfaces blocks below.
- **Wave 2:** Task 5 (runner, CLI, integration) once 1–4 are green.

---

### Task 0: Environment

**Files:** Create `.venv/` (gitignored already); Modify `requirements.txt`; Create `groundseg/agent/__init__.py` (empty).

- [ ] **Step 1:** `python3 -m venv .venv && .venv/bin/pip install -q "anthropic>=1.0" "websockets>=12"`. Expected: exits 0.
- [ ] **Step 2:** Append `anthropic>=1.0` to `requirements.txt`.
- [ ] **Step 3:** `.venv/bin/python -c "import anthropic; print(anthropic.__version__)"` prints a 1.x version, and `.venv/bin/python -m unittest discover -s tests -t .` passes (existing suite).

---

### Task 1: Action schema, cost estimator, policy gate

**Files:**
- Create: `groundseg/agent/schema.py`, `groundseg/agent/costs.py`, `groundseg/agent/gate.py`
- Test: `tests/test_agent_gate.py` (fixture `tests/fixtures/schema_v18.json` already exists: `{"actions": [{"kind", "fields", "required", "notes"}, ...]}`)

**Interfaces:**
- Consumes: nothing from other tasks.
- Produces:
```python
# schema.py
class ActionSchema:
    kinds: set[str]
    @classmethod
    def from_server(cls, schema_json: dict) -> "ActionSchema"
    def validate(self, action: Any) -> list[str]          # [] == valid
    def validate_batch(self, actions: Any) -> list[str]   # also enforces 1..64 items
    def describe(self, kinds: list[str]) -> list[dict]    # raw schema entries

# costs.py
@dataclass
class CostContext:
    spot_prices: dict[str, float]      # commodity -> $/t (catalog["spot_prices_earth"])
    blueprints: dict[str, dict]        # keyed by BOTH blueprint id and name
    hitl_flight_fee: float = 2000.0
    hitl_autonomy_fee: float = 750.0
def estimate_action_cost(action: dict, ctx: CostContext) -> float
def estimate_batch_cost(actions: list[dict], ctx: CostContext) -> float

# gate.py
@dataclass
class GateConfig:
    reserve_floor: float = 500_000.0
    max_spend_per_cycle: float = 300_000.0
    max_spend_per_hour: float = 600_000.0
    test_budget: float = 5_000.0
    pilot_min_ticks: int = 10
    stop_file: Path = ROOT / "data" / "STOP"     # ROOT from groundseg.config
    blocked_kinds: frozenset[str] = frozenset({"draw_credit"})
    flagged_kinds: frozenset[str] = frozenset({"scrap_assembly", "delete_blueprint", "delete_flight_software",
        "delete_site_autonomy", "cancel_listing", "cancel_p2p_proposal", "cancel_market_order", "cancel_queued_command"})
@dataclass
class GateContext:
    cash: float | None
    cycle_spent: float
    hour_spent: float
    test_spent: float
    kit_blueprints: dict[str, str]                 # kit id or label -> blueprint name
    pair_history_ticks: dict[tuple[str, str], int] # (blueprint name, node) -> ticks observed
    losing_pairs: set[tuple[str, str]]
@dataclass
class GateVerdict:
    approved: bool
    est_cost: float
    reasons: list[str]
    flags: list[str]
    def to_dict(self) -> dict
class PolicyGate:
    def __init__(self, config: GateConfig, schema: ActionSchema, costs: CostContext)
    def stopped(self) -> bool
    def check(self, actions: list[dict], ctx: GateContext, rationale: str = "") -> GateVerdict
    def check_test_stand(self, kind: str, ctx: GateContext) -> GateVerdict
```

Cost rules (`estimate_action_cost`): `spot_trade` = `spot_prices[commodity] × delta_tonnes` if delta > 0 else 0; `build_assembly` = blueprint `import_cost`; `post_market_order` side `buy` = `limit_price × quantity`, else 0; `buy_depot_fuel` = `max_unit_price × sum(propellant.values())`; `propose_p2p_contract` = `payment`; `submit_rfp_bid` = `0.10 × ask_payout`; `commission_shipyard_build` = `max_fee_per_t × blueprint dry_mass_t`; `build_earth_pad` = 1,000,000 (conservative, unknown); `repair_assembly` = 25,000 (conservative; it's $0 off-Earth but cash on Earth); unknown commodity or blueprint for a cost-bearing kind = 1,000,000 (conservative); all other kinds = 0.

Gate order (`check`): STOP file → reject all ("kill switch"); schema errors → reject; blocked kinds → reject; `est_cost > 0 and cash is None` → reject ("cash unknown"); `cash - est_cost < reserve_floor` → reject; `cycle_spent + est_cost > max_spend_per_cycle` → reject; `hour_spent + est_cost > max_spend_per_hour` → reject; pilot rule: for each `launch_transit` with `kits`, count kits per `(kit_blueprints[kit], destination_node)` whose `pair_history_ticks` < `pilot_min_ticks`; any count > 1 → reject ("pilot rule"); any such pair in `losing_pairs` and `"NEW EVIDENCE:"` not in rationale → reject. Flagged kinds go into `flags` without rejecting. Reasons must name the rule and the numbers.

- [ ] **Step 1: Write failing tests** in `tests/test_agent_gate.py`:
  - `test_validate_rejects_malformed`: unknown kind, missing `assembly_id` on `repair_assembly`, a non-dict item and 65 items each give a non-empty error list; `{"kind": "repair_assembly", "assembly_id": "asm-1"}` gives `[]`.
  - `test_spot_trade_cost`: lox at 140.4 $/t × 100 t → 14,040; a sale (−100 t) → 0.
  - `test_build_assembly_cost_uses_import_cost`: blueprint SunSat-1 `import_cost` 111,000 → 111,000 (by id and by name).
  - `test_reserve_floor`: cash 700,000, batch costing 250,000 → rejected, reason contains `"reserve"`; costing 150,000 → approved.
  - `test_cycle_and_hour_caps`: cycle_spent 200,000 + 150,000 → rejected; hour_spent 500,000 + 150,000 → rejected.
  - `test_draw_credit_blocked`: any `draw_credit` → rejected.
  - `test_unknown_cash_rejects_spend`: cash None + 14,040 spot buy → rejected; cash None + `set_policy` → approved.
  - `test_stop_file_blocks_everything`: config `stop_file` pointing to an existing temp file → even `set_policy` rejected.
  - `test_pilot_rule`: 3 kits of SunSat-1 to `geo_ring` with no history → rejected; 1 kit → approved; 3 kits with history 12 ticks → approved.
  - `test_losing_pair_needs_evidence`: 1 kit SunSat-1 to `sso_polar` in `losing_pairs` → rejected; same with rationale containing `NEW EVIDENCE: ...` → approved.
  - `test_flags_irreversible`: `scrap_assembly` approved with `"scrap_assembly"` in flags.
  - `test_test_stand_budget`: test_spent 4,500 + autonomy fee 750 → rejected; test_spent 0 → approved.
- [ ] **Step 2:** Run `.venv/bin/python -m unittest tests.test_agent_gate -v`. Expected: FAIL (ImportError).
- [ ] **Step 3:** Implement `schema.py`, `costs.py`, `gate.py` per the Interfaces and rules above.
- [ ] **Step 4:** Run the same command. Expected: all PASS.

---

### Task 2: Agent memory (SQLite tables)

**Files:**
- Create: `groundseg/agent/memory.py`
- Test: `tests/test_agent_memory.py`

**Interfaces:**
- Consumes: `groundseg.db.Store` (has `.conn`, a `sqlite3.Connection` with `row_factory=sqlite3.Row`, autocommit).
- Produces:
```python
@dataclass
class Lesson:
    id: int; text: str; evidence: str; created_tick: int | None
SEED_LESSONS: list[tuple[str, str]]   # (text, evidence)
class AgentMemory:
    def __init__(self, store: Store)   # CREATE TABLE IF NOT EXISTS agent_* tables
    def seed_default_lessons(self) -> int          # idempotent; inserts SEED_LESSONS only if lessons table is empty; returns count inserted
    def add_lesson(self, text: str, evidence: str, tick: int | None = None) -> int
    def retire_lesson(self, lesson_id: int) -> bool
    def lessons(self) -> list[Lesson]               # active only, oldest first
    def record_decision(self, cycle_id: str, tick: int | None, actions: list[dict], verdict: dict, rationale: str,
                        expected_value: float | None, confidence: float | None,
                        idempotency_key: str | None, status: str) -> int
    def recent_decisions(self, limit: int = 10) -> list[dict]   # newest first; actions/verdict decoded from JSON
    def record_spend(self, tick: int | None, amount: float, source: str, now: float | None = None) -> None
    def spent_since(self, since_ts: float) -> float
    def total_spent(self, source_prefix: str = "") -> float
    def record_llm_usage(self, cycle_id: str, model: str, input_tokens: int, output_tokens: int,
                         cache_read_tokens: int, cache_write_tokens: int, cost_usd: float) -> None
    def llm_spend_total(self) -> float
    def add_watch(self, condition: str, note: str, tick: int | None = None) -> int
    def watches(self, active_only: bool = True) -> list[dict]
    def close_watch(self, watch_id: int) -> None
    def record_cycle_report(self, cycle_id: str, tick: int | None, trigger: str, report: str, cost_usd: float) -> None
    def cycle_reports(self, limit: int = 5) -> list[dict]       # newest first
```
`SEED_LESSONS` (exact texts):
1. "SunSat-1 at sso_polar wore ~2.5% health/tick at any duty cycle and burned out (>395 K) after ~36 ticks; 3 units cost $796k and earned $43k." — evidence "receipts/telemetry ticks 1086-1139"
2. "sso_polar shows 100% collision risk and >100 t debris; unpowered hulls there get hit repeatedly." — evidence "catalog nodes + impact events ticks 816-1100"
3. "Off-Earth repair needs a co-located Fabricator, ShipyardCore or FrameMobile; one robotic repair restored three SunSats at leo_freeflyer to 100% using 0.42 t structural_parts each." — evidence "receipts ticks 1119, 1398"
4. "Orbital compute is oversupplied (>250% of demand capacity); beamed energy was ~14% saturated at tick 1164." — evidence "market macro tick 1164"
5. "Vacuum-only blueprints (SunSat-2/3/6) cannot be launched from Earth; they need an orbital shipyard with local BOM." — evidence "receipt tick 1076"

- [ ] **Step 1: Write failing tests** in `tests/test_agent_memory.py` using `Store(tmp_path/"t.sqlite3")`:
  - `test_seed_is_idempotent`: first call returns 5, second returns 0, `len(lessons()) == 5`.
  - `test_retire_lesson`: add then retire → not in `lessons()`; retiring again returns False.
  - `test_decision_roundtrip`: record two decisions → `recent_decisions(1)[0]` is the second, with `actions` as a list and `verdict` as a dict.
  - `test_spend_window`: spend 100 at now−4000 and 200 at now−10 → `spent_since(now−3600) == 200`; `total_spent("test_stand")` counts only that source prefix.
  - `test_llm_total`: two usage rows of 0.5 and 0.25 → 0.75.
  - `test_watches`: add, list, close → `watches()` empty, `watches(active_only=False)` has 1.
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_agent_memory -v` → FAIL (ImportError).
- [ ] **Step 3:** Implement `memory.py`. Tables: `agent_lessons`, `agent_decisions`, `agent_spend`, `agent_llm_usage`, `agent_watches`, `agent_cycles`.
- [ ] **Step 4:** Same command → all PASS.

---

### Task 3: Game-state facade, digest, read tools

**Files:**
- Create: `groundseg/agent/state.py`, `groundseg/agent/digest.py`, `groundseg/agent/tools.py`
- Modify: `groundseg/client.py` (add `get_text(self, path: str) -> str` for the `/docs/*` and `/SKILL.md` pages; same retry policy as GETs)
- Test: `tests/test_agent_tools.py`

**Interfaces:**
- Consumes: `Store` (methods `latest_snapshot`, `snapshot`, `latest_pulse`, `receipts_since`, `flights`, and table `assembly_telemetry`, `events`, `market_snapshots`); `SpaceRaceClient` (`telemetry_compact`, `catalog`, `market_macro`, `leaderboard`, `rfps`, `listings`, `comms`, `contracts`, `orderbook`, `_request("GET", "/v1/schema")`, new `get_text`); `AgentMemory` (Task 2: `lessons()`, `recent_decisions()`, `cycle_reports()`); astro helpers `groundseg.astro.launch.solve_azimuth`, `groundseg.astro.transfer.porkchop`; `groundseg.twin.vm.validate`.
- Produces:
```python
# state.py
SNAPSHOT_EVERY_TICKS = 9
class GameState:
    def __init__(self, store: Store, client: SpaceRaceClient)
    def pulse(self) -> dict | None
    def tick(self) -> int | None
    def cash(self) -> float | None                     # from latest pulse
    def snapshot(self, force: bool = False) -> dict | None   # compact telemetry, cached in state_snapshots 'telemetry_compact'
    def catalog(self) -> dict                          # cached 'catalog' snapshot, else client.catalog()
    def schema(self) -> dict                           # cached 'schema' snapshot, else GET /v1/schema
    def market(self, source: str) -> dict | None       # latest market_snapshots row: leaderboard|listings|macro|orderbook|rfps
    def asset_latest(self) -> dict[str, dict]          # latest assembly_telemetry data per assembly_id
    def asset_series(self, assembly_id: str, limit: int = 200) -> list[dict]   # oldest first
    def events(self, since_tick: int, category: str | None = None, limit: int = 50) -> list[dict]
    def receipts(self, since_tick: int, limit: int = 50) -> list[dict]
    def doc(self, name: str) -> str                    # name in {"skill","protocol","actions","physics","flight-vm"}; disk cache data/docs/<name>.md

# digest.py
MATCH_END_TICK = 10080
def asset_metrics(series: list[dict]) -> dict   # keys: health, bus_temp_k, node_id, wear_per_tick, ticks_to_5pct (None if not wearing), samples
def build_digest(state: GameState, memory: AgentMemory) -> str   # plain text, < 12,000 chars

# tools.py
@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict      # JSON Schema, additionalProperties False
    handler: Callable[[dict], Any]
def build_read_tools(state: GameState, memory: AgentMemory) -> list[ToolSpec]
```
Read tools, in this fixed order (names exact): `get_state`, `get_market`, `get_catalog`, `get_events`, `get_receipts`, `get_asset_history`, `get_leaderboard`, `get_rfps`, `get_listings`, `get_comms`, `get_contracts`, `read_docs`, `get_action_schema`, `solve_azimuth`, `plan_transfer`, `validate_program`, `economics`. Every handler returns JSON-serialisable data truncated to ≤20,000 chars of JSON (`get_catalog` takes `section` + optional `id`/`filter`, never returns the whole catalog). `economics` input: `capex_usd`, `revenue_per_tick`, `wear_per_tick`, `repair_cost_per_25pct` (optional), `remaining_ticks` → returns `lifetime_ticks`, `gross_revenue`, `net`, `payback_ticks`. The digest contains: tick and ticks left, cash, NEV, off-Earth value, beamed/compute revenue, each assembly via `asset_metrics`, market sectors (clearing price, saturation), open RFP count, receipts and alert events since the last cycle report's tick, the last 10 decisions (kinds, verdict, status), and active lessons.

- [ ] **Step 1: Write failing tests** in `tests/test_agent_tools.py` with a temp `Store` and a `FakeClient` that counts `telemetry_compact` calls:
  - `test_snapshot_respects_quota`: pulse at tick 100; call `snapshot()` 5 times → 1 client call; pulse tick 105 → still 1; pulse tick 110 → 2.
  - `test_asset_metrics_wear`: series with health 0.97, 0.95, 0.92, 0.90 over 4 ticks → `wear_per_tick` ≈ 0.0233 (±0.002), `ticks_to_5pct` ≈ 36 (±3).
  - `test_digest_contains_key_facts`: seed pulse (cash 1,275,967), two assets, one lesson → digest contains `"1,275,967"`, both asset ids, the lesson text, and is < 12,000 chars.
  - `test_tool_names_and_order`: names equal the list above exactly; every `input_schema` has `"type": "object"`.
  - `test_economics_tool`: capex 265,000, revenue 725/tick, wear 0.025, remaining 8,600 → `lifetime_ticks` 38 (±2), `net` < 0.
  - `test_tool_output_truncated`: `get_catalog` with a huge fake catalog returns ≤20,000 chars of JSON.
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_agent_tools -v` → FAIL.
- [ ] **Step 3:** Implement `state.py`, `digest.py`, `tools.py`, `client.get_text`.
- [ ] **Step 4:** Same command → all PASS.

---

### Task 4: Planner (Claude tool loop, prompt, act/memory tools)

**Files:**
- Create: `groundseg/agent/prompt.py`, `groundseg/agent/llm.py`
- Test: `tests/test_agent_llm.py`

**Interfaces:**
- Consumes (from Tasks 1–3, exact): `ToolSpec`, `PolicyGate.check/check_test_stand`, `GateContext`, `GateVerdict.to_dict`, `ActionSchema.describe`, `AgentMemory.record_decision/record_spend/record_llm_usage/add_lesson/retire_lesson/add_watch/record_cycle_report/llm_spend_total`.
- Produces:
```python
# prompt.py
SYSTEM_PROMPT: str     # frozen text; no timestamps or ids

# llm.py
MODEL = "claude-opus-5-5"
PRICES_PER_MTOK = {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00}
LLM_CAP_USD = 150.0
class Dispatcher(Protocol):
    def dispatch(self, cycle_id: str, batch_index: int, actions: list[dict], intent: str) -> dict
        # returns {"status": "dry_run"|"queued"|"rejected"|"ambiguous"|"duplicate", "idempotency_key": str, "response": Any}
@dataclass
class CycleResult:
    cycle_id: str; report: str; batches_submitted: int; batches_approved: int
    llm_cost_usd: float; stop_reason: str
def usage_cost(usage) -> float     # from response.usage fields input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens
class Planner:
    def __init__(self, client, read_tools: list[ToolSpec], gate: PolicyGate, memory: AgentMemory,
                 dispatcher: Dispatcher, gate_context: Callable[[float], GateContext],
                 test_stand: Callable[[str, dict], dict], effort: str = "high", max_turns: int = 25)
    def tool_definitions(self) -> list[dict]   # read tools + act/memory tools, fixed order, last one carries cache_control
    def run_cycle(self, digest: str, tick: int | None, trigger: str) -> CycleResult
```
Act and memory tools defined in `llm.py` (names exact): `submit_actions` (`actions` array of objects, `rationale` string, `expected_value_usd` number, `confidence` number 0..1), `run_test_stand` (`kind` enum `flight|autonomy`, `body` object), `record_lesson` (`text`, `evidence`), `retire_lesson` (`lesson_id` integer), `set_watch` (`condition` string like `"asm-37735.health < 0.5"` or `"cash < 800000"`, `note`), `finish_cycle` (`report` string). All tools: `eager_input_streaming: True`; validate each parsed input against its schema before running; invalid → `is_error` tool result naming the problem.

`run_cycle` behaviour: `cycle_id = f"c{tick}-{trigger}"[:40]` made unique with a short hash of the digest; if `memory.llm_spend_total() >= LLM_CAP_USD` return immediately with `stop_reason="llm_cap"`. Messages: one user message containing the digest. Loop up to `max_turns`: `client.beta.messages.stream(model=MODEL, max_tokens=64000, system=[{"type":"text","text":SYSTEM_PROMPT,"cache_control":{"type":"ephemeral"}}], tools=self.tool_definitions(), messages=messages, thinking={"type":"adaptive"}, output_config={"effort": effort}, betas=["server-side-fallback-2026-07-01"], fallbacks="default")` → `get_final_message()`. Record usage cost each turn. Append the full `response.content` as the assistant turn. Stop on `end_turn`, `refusal`, `max_tokens`, or `finish_cycle`. For each `tool_use`: run read handlers; for `submit_actions` call `gate.check(actions, gate_context(est), rationale)` → if rejected return the verdict as `is_error`; if approved call `dispatcher.dispatch(cycle_id, batch_index, actions, intent=rationale[:200])`, `memory.record_spend` with the estimate when status is `queued` or `dry_run`, and `memory.record_decision` in every case. Return all tool results in one user message. On `anthropic.APIError` (catch typed subclasses most-specific first) → `stop_reason="api_error:<class>"`, journal it, return. Always end by `memory.record_cycle_report`.

`SYSTEM_PROMPT` content (the implementer writes the prose; it must state): role = autonomous CEO of team Starbound (`co-36931`) in the Space Race sim; objective = maximise final NEV by match end (tick 10080) with risk-adjusted decisions; NEV formula (cash + escrow + 1.10× active off-Earth infra, ≤5% health wrecks at 0.05× + fleets/kits/boosters/pads + stockpiles − debt); every action costs real in-game money and is checked by a gate it cannot override, whose rules it lists (the Global Constraints numbers); prefer measured evidence (`get_asset_history`, `economics`) over assumptions; pilot one unit before scaling; holding cash is a valid choice; off-Earth assemblies need site autonomy bound and heat management; actions are store-and-forward off-Earth and only receipts prove success; HTTP 200 = queued; it inherits 3 SunSats + a repair bot at `leo_freeflyer`; record lessons when a result surprises it; end each cycle with `finish_cycle` giving what it did, expected NEV effect, what to check next.

- [ ] **Step 1: Write failing tests** in `tests/test_agent_llm.py` using a `FakeAnthropic` whose `beta.messages.stream(...)` returns a context manager yielding scripted messages (objects with `.content`, `.stop_reason`, `.usage`), plus a fake gate/dispatcher/memory or real ones on a temp Store:
  - `test_read_tool_then_finish`: script = [tool_use get_state] → [tool_use finish_cycle] → result `stop_reason == "finish_cycle"`, a cycle report recorded, both turns' usage cost recorded.
  - `test_submit_actions_rejected_returns_error`: gate rejects → the next request's last user message has a `tool_result` with `is_error: True` containing the reason; dispatcher not called; decision recorded with status `"rejected_by_gate"`.
  - `test_submit_actions_approved_dispatches`: gate approves → dispatcher called once with `batch_index 0`; spend recorded; decision status equals dispatcher status.
  - `test_malformed_tool_input_returns_error`: `submit_actions` input without `actions` → `is_error` result, no gate call.
  - `test_api_error_ends_cycle_cleanly`: stream raises `anthropic.APIConnectionError` → `stop_reason` starts with `"api_error"`, report recorded, no exception escapes.
  - `test_llm_cap_skips_cycle`: `llm_spend_total()` returns 150 → no API call, `stop_reason == "llm_cap"`.
  - `test_usage_cost`: 1,000,000 input + 100,000 output + 0 cache → $6.00.
  - `test_request_shape`: the first request uses `model="claude-opus-5-5"`, `thinking={"type":"adaptive"}`, `fallbacks="default"`, the fallback beta, and a system block with `cache_control`.
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_agent_llm -v` → FAIL.
- [ ] **Step 3:** Implement `prompt.py` and `llm.py`.
- [ ] **Step 4:** Same command → all PASS.

---

### Task 5: Runner, reflexes, dispatcher, CLI, end-to-end dry run

**Files:**
- Create: `groundseg/agent/runner.py`
- Modify: `groundseg/__main__.py` (add `agent` subcommand), `GROUND_SEGMENT.md` (Run section: agent commands)
- Test: `tests/test_agent_runner.py`

**Interfaces:**
- Consumes: everything above; `Store.outbox_get/outbox_put/outbox_update`; `SpaceRaceClient.actions(actions, idempotency_key)`, `test_stand_flight`, `test_stand_autonomy`; `groundseg.config.load_config`, `redact`.
- Produces:
```python
CADENCE_TICKS = 20
TRIGGER_CATEGORIES = {"thermal_runaway", "impact", "subsystem_fault"}
class OutboxDispatcher:      # implements llm.Dispatcher
    def __init__(self, store: Store, client: SpaceRaceClient, live: bool, company_id: str, stop_file: Path)
    def dispatch(self, cycle_id: str, batch_index: int, actions: list[dict], intent: str) -> dict
def evaluate_watch(condition: str, state: GameState) -> bool | None     # None = cannot evaluate
def thermal_reflex(asset_latest: dict[str, dict]) -> list[dict]        # set_policy actions
class AgentRunner:
    def __init__(self, cfg, store: Store, live: bool = False, planner: Planner | None = None,
                 state: GameState | None = None, memory: AgentMemory | None = None)
    def tick_once(self) -> dict      # {"tick", "reflex_actions", "cycle": CycleResult | None, "trigger"}
    def run(self, iters: int | None = None, sleep_s: float = 1.0) -> None
def load_anthropic_key() -> None     # sets ANTHROPIC_API_KEY from .env if absent; never logs it
```
Behaviour: `OutboxDispatcher` key = `f"{company_id}-{cycle_id}-b{batch_index}"[:120]`; existing key → `{"status": "duplicate"}` without sending; STOP file → `{"status": "stopped"}`; dry-run stores `dry_run`; live posts and records `queued` / `rejected` / `ambiguous` exactly like `ControlDaemon.dispatch`. `thermal_reflex`: bus_temp_k > 370 → `{"kind":"set_policy","assembly_id":id,"duty_cycle":0.0}`; > 340 → `duty_cycle 0.5`; only for assemblies not on an `earth_*` node; reflex actions go through `gate.check` and the dispatcher with `cycle_id=f"reflex{tick}"`. Triggers: a new event in `TRIGGER_CATEGORIES`, a failed receipt (`ok == 0`), an `order_fill`, a `dm_received`, a new RFP id, |cash change| > 100,000 since last cycle, a watch evaluating True (then closed), or `tick - last_cycle_tick >= CADENCE_TICKS`. Never two cycles at once (run synchronously). `gate_context(est)` builds `GateContext` from `state.cash()`, `memory.spent_since(now-3600)`, per-cycle spend, `memory.total_spent("test_stand")`, kit→blueprint map from the snapshot, `pair_history_ticks` from assembly telemetry (blueprint name by assembly label/blueprint id in snapshot, node, count of samples), and losing pairs `{("SunSat-1","sso_polar")}` plus any lesson-derived pairs (builder's call).

CLI: `python -m groundseg agent run [--live] [--iters N]`, `agent status` (mode, tick, cash, LLM spend, last 3 cycle reports, STOP state), `agent journal [--n 20]` (recent decisions with verdicts), `agent lessons`.

- [ ] **Step 1: Write failing tests** in `tests/test_agent_runner.py`:
  - `test_dispatch_is_idempotent`: dispatch the same `(cycle_id, batch_index)` twice in dry-run → second returns `"duplicate"`, one outbox row.
  - `test_stop_file_blocks_reflex`: hot asset (bus 380 K, node `leo_freeflyer`) + STOP file → no outbox rows.
  - `test_thermal_reflex_levels`: 350 K → duty 0.5; 380 K → duty 0.0; earth node → none.
  - `test_evaluate_watch`: `"asm-1.health < 0.5"` true when health 0.4; `"cash < 800000"` uses pulse cash; malformed → None.
  - `test_cycle_cadence_and_triggers`: with a fake planner, ticks 100→119 no cycle after the first; tick 120 cycle; a `thermal_runaway` event at tick 105 forces a cycle.
  - `test_live_flag_default_false`: `AgentRunner(cfg, store)` dispatches only `dry_run`.
- [ ] **Step 2:** `.venv/bin/python -m unittest tests.test_agent_runner -v` → FAIL.
- [ ] **Step 3:** Implement `runner.py`, CLI wiring, docs.
- [ ] **Step 4:** Same command → PASS; then the whole suite `.venv/bin/python -m unittest discover -s tests -t .` → PASS.
- [ ] **Step 5: Dry-run smoke (needs Anthropic credentials; ingestor running):** `.venv/bin/python -m groundseg agent run --iters 30`. Expected: at least one cycle report in `agent status`, decisions in `agent journal`, outbox rows only with status `dry_run`, LLM spend reported. If credentials are missing, stop and report that instead.
