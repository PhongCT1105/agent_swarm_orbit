"""Offline tests for the swarm organization and runner (scripted fake Claude, temp SQLite)."""
import threading
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2

from groundseg.agent.costs import CostContext, estimate_batch_cost
from groundseg.agent.gate import GateConfig, GateContext, PolicyGate
from groundseg.agent.llm import usage_cost, validate_input
from groundseg.agent.memory import AgentMemory
from groundseg.agent.org import BY_KEY, CEO_LLM_CAP_USD, DEPARTMENTS, action_owners, due_departments
from groundseg.agent.runner import OutboxDispatcher, evaluate_watch, thermal_reflex
from groundseg.agent.schema import ActionSchema
from groundseg.agent.swarm import Organization
from groundseg.db import Store

FX = Path(__file__).parent / "fixtures"
SCHEMA = ActionSchema.from_server(json.loads((FX / "schema_v18.json").read_text()))
USAGE = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0, cache_creation_input_tokens=0)


def tool_use(name, inp, i=0):
    return SimpleNamespace(type="tool_use", name=name, input=inp, id=f"tu_{name}_{i}")


def msg(*blocks, stop="tool_use"):
    return SimpleNamespace(content=list(blocks), stop_reason=stop, usage=USAGE)


class FakeStream:
    def __init__(self, m):
        self.m = m

    def __enter__(self):
        if isinstance(self.m, Exception):
            raise self.m
        return self

    def __exit__(self, *a):
        return False

    def get_final_message(self):
        return self.m


class FakeAnthropic:
    """Routes each request to a script chosen by a marker in the system prompt."""

    def __init__(self, scripts):
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **kw):
        self.requests.append(dict(kw, messages=list(kw["messages"])))
        system = kw["system"][0]["text"]
        for marker, script in self.scripts.items():
            if marker in system:
                return FakeStream(script.pop(0) if script else msg(tool_use("finish", {"report": "done"}), stop="tool_use"))
        return FakeStream(msg(tool_use("finish", {"report": "idle"})))


class FakeDispatcher:
    def __init__(self):
        self.calls = []

    def dispatch(self, cycle_id, batch_index, actions, intent):
        self.calls.append((cycle_id, batch_index, actions))
        return {"status": "dry_run", "idempotency_key": f"{cycle_id}-b{batch_index}"}


def make_org(tmp, scripts, cash=1_275_967.0, stop_file=None):
    store = Store(Path(tmp) / "t.sqlite3")
    mem = AgentMemory(store)
    costs = CostContext(spot_prices={"lox": 140.4, "lch4": 330.0}, blueprints={})
    gate = PolicyGate(GateConfig(stop_file=stop_file or Path(tmp) / "STOP"), SCHEMA, costs)
    disp = FakeDispatcher()

    def gctx(cycle_spent):
        return GateContext(cash=cash, cycle_spent=cycle_spent, hour_spent=mem.spent_since(0), test_spent=0.0,
                           kit_blueprints={}, pair_history_ticks={}, losing_pairs=set())

    client = FakeAnthropic(scripts)
    org = Organization(client=client, memory=mem, gate=gate, dispatcher=disp, read_tools=[], gate_context=gctx,
                       estimate_cost=lambda a: estimate_batch_cost(a, costs), digest_fn=lambda: "DIGEST",
                       cash_fn=lambda: cash, parallel=2)
    return org, mem, disp, client, store


class TestOrgChart(unittest.TestCase):
    def test_every_owned_action_is_a_real_game_action(self):
        for kind in action_owners():
            self.assertIn(kind, SCHEMA.kinds, kind)

    def test_llm_caps_sum_to_total(self):
        self.assertAlmostEqual(sum(d.llm_cap_usd for d in DEPARTMENTS) + CEO_LLM_CAP_USD, 150.0)

    def test_due_departments(self):
        self.assertEqual(set(due_departments(100, {}, False)), set(BY_KEY))
        last = {k: 100 for k in BY_KEY}
        self.assertEqual(set(due_departments(120, last, False)), {"market", "ops"})
        self.assertIn("ops", due_departments(105, last, True))
        self.assertNotIn("launch", due_departments(105, last, True))


class TestSwarmCycle(unittest.TestCase):
    def test_routine_proposal_and_ceo_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            scripts = {
                "YOUR DEPARTMENT: Fleet Operations": [msg(tool_use("execute_routine", {
                    "actions": [{"kind": "set_policy", "assembly_id": "asm-1", "duty_cycle": 0.8}],
                    "rationale": "cool down"})), msg(tool_use("finish", {"report": "ops ok"}))],
                "YOUR DEPARTMENT: Launch & Logistics": [msg(tool_use("submit_proposal", {
                    "title": "buy lox", "actions": [{"kind": "spot_trade", "node_id": "earth_vandenberg",
                                                     "commodity": "lox", "delta_tonnes": 100}],
                    "rationale": "fuel for pilot", "expected_value_usd": 50000, "confidence": 0.6})),
                    msg(tool_use("finish", {"report": "proposed"}))],
                "YOUR ROLE: CEO": [msg(tool_use("set_budget", {"department": "launch", "amount": 50000,
                                                                  "reason": "pilot"})),
                                      msg(tool_use("decide", {"proposal_id": 1, "decision": "approve"})),
                                      msg(tool_use("finish", {"report": "approved"}))],
            }
            org, mem, disp, client, store = make_org(tmp, scripts)
            out = org.run_cycle(500, "cadence", ["ops", "launch"])
            self.assertEqual(out.runs["ops"].stop_reason, "finish")
            self.assertEqual(out.runs["ceo"].stop_reason, "finish")
            kinds = [c[2][0]["kind"] for c in disp.calls]
            self.assertEqual(sorted(kinds), ["set_policy", "spot_trade"])
            prop = mem.proposals(limit=5)[0]
            self.assertEqual(prop["status"], "executed")
            self.assertAlmostEqual(mem.department_budget("launch"), 50000 - 15219.80, places=2)  # ask + AMM impact
            self.assertGreater(mem.llm_spend_total(), 0)
            self.assertEqual(len(mem.cycle_reports(5)), 1)

    def test_unowned_action_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            scripts = {"YOUR DEPARTMENT: Launch & Logistics": [msg(tool_use("submit_proposal", {
                "title": "x", "actions": [{"kind": "set_policy", "assembly_id": "a", "duty_cycle": 1}],
                "rationale": "r", "expected_value_usd": 1, "confidence": 0.5}))]}
            org, mem, disp, client, store = make_org(tmp, scripts)
            org.run_cycle(500, "cadence", ["launch"], run_ceo=False)
            second = client.requests[1]["messages"][-1]["content"][0]
            self.assertTrue(second["is_error"])
            self.assertIn("does not own", second["content"])
            self.assertEqual(mem.proposals(), [])

    def test_ceo_budget_capped_by_cash_minus_reserve(self):
        with tempfile.TemporaryDirectory() as tmp:
            scripts = {"YOUR ROLE: CEO": [msg(tool_use("set_budget", {"department": "launch", "amount": 900000,
                                                                         "reason": "all in"}))]}
            org, mem, disp, client, store = make_org(tmp, scripts, cash=1_000_000)
            org.run_cycle(500, "cadence", [])
            res = client.requests[1]["messages"][-1]["content"][0]
            self.assertTrue(res["is_error"])
            self.assertEqual(mem.department_budget("launch"), 0.0)

    def test_gate_rejection_marks_proposal(self):
        with tempfile.TemporaryDirectory() as tmp:
            scripts = {
                "YOUR DEPARTMENT: Launch & Logistics": [msg(tool_use("submit_proposal", {
                    "title": "buy", "actions": [{"kind": "spot_trade", "node_id": "earth_vandenberg",
                                                 "commodity": "lox", "delta_tonnes": 100}],
                    "rationale": "r", "expected_value_usd": 1, "confidence": 0.5}))],
                "YOUR ROLE: CEO": [msg(tool_use("set_budget", {"department": "launch", "amount": 50000, "reason": "r"})),
                                   msg(tool_use("decide", {"proposal_id": 1, "decision": "approve"}))],
            }
            org, mem, disp, client, store = make_org(tmp, scripts)
            mem.record_spend(None, 590_000, "earlier")      # hour cap $600k nearly used
            org.run_cycle(500, "cadence", ["launch"])
            p = mem.proposals()[0]
            self.assertEqual(p["status"], "gate_rejected")
            self.assertIn("hour cap", p["status_note"])
            self.assertEqual(disp.calls, [])
            self.assertEqual(mem.department_budget("launch"), 50000)

    def test_api_error_does_not_stop_company(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
            scripts = {"YOUR DEPARTMENT: Market Intelligence": [err], "YOUR DEPARTMENT: Fleet Operations": [msg(tool_use("finish", {"report": "ok"}))]}
            org, mem, disp, client, store = make_org(tmp, scripts)
            out = org.run_cycle(500, "cadence", ["market", "ops"], run_ceo=False)
            self.assertTrue(out.runs["market"].stop_reason.startswith("api_error"))
            self.assertEqual(out.runs["ops"].stop_reason, "finish")

    def test_llm_cap_skips_department(self):
        with tempfile.TemporaryDirectory() as tmp:
            org, mem, disp, client, store = make_org(tmp, {})
            mem.record_department_llm("ops", 100.0)
            out = org.run_cycle(500, "cadence", ["ops"], run_ceo=False)
            self.assertEqual(out.runs["ops"].stop_reason, "llm_cap")
            self.assertEqual(client.requests, [])

    def test_request_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            org, mem, disp, client, store = make_org(tmp, {})
            org.run_cycle(500, "cadence", ["ops"], run_ceo=False)
            r = client.requests[0]
            self.assertEqual(r["model"], "claude-opus-5-5")
            self.assertEqual(r["thinking"], {"type": "adaptive"})
            self.assertEqual(r["fallbacks"], "default")
            self.assertIn("server-side-fallback-2026-07-01", r["betas"])
            self.assertIn("cache_control", r["system"][0])
            self.assertIn("cache_control", r["tools"][-1])


class TestSafetyHook(unittest.TestCase):
    def _run(self, safety):
        with tempfile.TemporaryDirectory() as tmp:
            scripts = {"YOUR DEPARTMENT: Fleet Operations": [msg(tool_use("execute_routine", {
                "actions": [{"kind": "set_policy", "assembly_id": "asm-1", "duty_cycle": 0.8}], "rationale": "r"}))]}
            org, mem, disp, client, store = make_org(tmp, scripts)
            org.safety = safety
            org.run_cycle(500, "cadence", ["ops"], run_ceo=False)
            res = client.requests[1]["messages"][-1]["content"][0]
            return res, disp, mem.recent_decisions(1)[0]

    def test_safety_block_rejects_before_gate(self):
        res, disp, dec = self._run(SimpleNamespace(check=lambda a, t, n: ["capex frozen: test"]))
        self.assertTrue(res["is_error"])
        self.assertIn("capex frozen", res["content"])
        self.assertEqual(disp.calls, [])
        self.assertEqual(dec["status"], "rejected_by_safety")

    def test_safety_crash_fails_closed(self):
        def boom(a, t, n):
            raise RuntimeError("bug")
        res, disp, dec = self._run(SimpleNamespace(check=boom))
        self.assertTrue(res["is_error"])
        self.assertEqual(disp.calls, [])

    def test_company_name_in_charter(self):
        with tempfile.TemporaryDirectory() as tmp:
            org, mem, disp, client, store = make_org(tmp, {})
            org.charter = org.charter  # default label
            self.assertIn("our company", org.charter)
            self.assertNotIn("{company}", org.charter)


class TestLlmHelpers(unittest.TestCase):
    def test_usage_cost(self):
        u = SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000, cache_read_input_tokens=0,
                            cache_creation_input_tokens=0)
        self.assertAlmostEqual(usage_cost(u), 6.0)

    def test_validate_input(self):
        schema = {"type": "object", "properties": {"n": {"type": "number", "minimum": 0}, "k": {"type": "string", "enum": ["a"]}},
                  "required": ["n"], "additionalProperties": False}
        self.assertEqual(validate_input(schema, {"n": 1, "k": "a"}), [])
        self.assertTrue(validate_input(schema, {}))
        self.assertTrue(validate_input(schema, {"n": -1}))
        self.assertTrue(validate_input(schema, {"n": 1, "zz": 2}))
        self.assertTrue(validate_input(schema, "nope"))


class TestRunnerPieces(unittest.TestCase):
    def test_thermal_reflex_levels(self):
        a = {"x": {"node_id": "leo_freeflyer", "bus_temp_k": 350, "health": 0.9},
             "y": {"node_id": "leo_freeflyer", "bus_temp_k": 380, "health": 0.9},
             "z": {"node_id": "earth_vandenberg", "bus_temp_k": 390, "health": 1.0}}
        out = {o["assembly_id"]: o["duty_cycle"] for o in thermal_reflex(a)}
        self.assertEqual(out, {"x": 0.5, "y": 0.0})

    def test_evaluate_watch(self):
        st = SimpleNamespace(cash=lambda: 700_000.0, asset_latest=lambda: {"asm-1": {"health": 0.4}})
        self.assertTrue(evaluate_watch("asm-1.health < 0.5", st))
        self.assertTrue(evaluate_watch("cash < 800000", st))
        self.assertFalse(evaluate_watch("cash > 800000", st))
        self.assertIsNone(evaluate_watch("garbage", st))

    def test_dispatch_idempotent_and_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            stop = Path(tmp) / "STOP"
            d = OutboxDispatcher(store, client=None, live=False, company_id="co-1", stop_file=stop)
            a = [{"kind": "set_policy", "assembly_id": "a", "duty_cycle": 0.5}]
            self.assertEqual(d.dispatch("c1", 0, a, "t")["status"], "dry_run")
            self.assertEqual(d.dispatch("c1", 0, a, "t")["status"], "duplicate")
            stop.write_text("x")
            self.assertEqual(d.dispatch("c1", 1, a, "t")["status"], "stopped")
            self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()


class TestLaunchHome(unittest.TestCase):
    def test_home_spaceport_from_stream_hello(self):
        from groundseg.agent.launch import LaunchPlanner
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            store.set_meta("hello", {"company_id": "co-38269", "home_spaceport_id": "earth_reykjavik"})
            st = SimpleNamespace(store=store, pulse=lambda: None, cached_snapshot=lambda: None)
            self.assertEqual(LaunchPlanner(st).home_spaceport(), "earth_reykjavik")


class TestKeyLoader(unittest.TestCase):
    def test_claude_api_key_alias(self):
        import os
        from groundseg.agent.runner import load_anthropic_key
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("SPACERACE_API_TOKEN=x\nCLAUDE_API_KEY=sk-test-123\n")
            saved = {k: os.environ.pop(k, None) for k in ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY")}
            try:
                load_anthropic_key(env)
                self.assertEqual(os.environ.get("ANTHROPIC_API_KEY"), "sk-test-123")
            finally:
                os.environ.pop("ANTHROPIC_API_KEY", None)
                for k, v in saved.items():
                    if v is not None:
                        os.environ[k] = v


class TestAgentLoop(unittest.TestCase):
    def _tool(self):
        from groundseg.agent.llm import AgentTool
        return AgentTool("probe", "p", {"type": "object", "properties": {}}, lambda i: {"ok": 1})

    def test_rolling_cache_breakpoint_on_last_block_only(self):
        from groundseg.agent.llm import run_agent
        fake = FakeAnthropic({"X": [msg(tool_use("probe", {}, 0)), msg(tool_use("probe", {}, 1)),
                                    msg(tool_use("finish", {"report": "r"}))]})
        run_agent(fake, agent="a", system="X", user="hi", tools=[self._tool(), self._finish()], max_turns=5)
        req = fake.requests[2]["messages"]
        marked = [(i, j) for i, m in enumerate(req) if isinstance(m["content"], list)
                  for j, b in enumerate(m["content"]) if isinstance(b, dict) and "cache_control" in b]
        self.assertEqual(marked, [(len(req) - 1, len(req[-1]["content"]) - 1)])
        self.assertEqual(fake.requests[0]["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})

    def test_turn_warning_and_salvaged_report(self):
        from groundseg.agent.llm import run_agent
        fake = FakeAnthropic({"X": [msg(tool_use("probe", {}, i)) for i in range(4)]})
        run = run_agent(fake, agent="a", system="X", user="hi", tools=[self._tool(), self._finish()], max_turns=3)
        self.assertEqual(run.stop_reason, "max_turns")
        self.assertIn("ran out of turns", run.text)
        last_user = fake.requests[2]["messages"][-1]["content"]
        self.assertTrue(any(b.get("type") == "text" and "turn(s) left" in b["text"] for b in last_user))

    def _finish(self):
        from groundseg.agent.llm import AgentTool
        return AgentTool("finish", "f", {"type": "object", "properties": {"report": {"type": "string"}}}, lambda i: {"ok": 1})


class TestThreadSafeStore(unittest.TestCase):
    def test_parallel_reads_and_writes(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            mem = AgentMemory(store)
            errors = []

            def worker(k):
                try:
                    for i in range(60):
                        mem.record_proposal(f"c{k}", "launch", f"t{i}", [{"kind": "spot_trade", "i": i}],
                                            1.0, None, None, "r", "e")
                        for p in mem.proposals(limit=20):
                            assert isinstance(p["actions"], list)
                except Exception as e:  # pragma: no cover - failure path
                    errors.append(repr(e))
            ts = [threading.Thread(target=worker, args=(k,)) for k in range(6)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(errors, [])
            self.assertEqual(len(mem.proposals(limit=1000)), 360)


class TestCeoLimitsTool(unittest.TestCase):
    def test_ceo_sets_limits_and_announces(self):
        from groundseg.agent.limits import SpendingLimits
        with tempfile.TemporaryDirectory() as tmp:
            scripts = {"YOUR ROLE: CEO": [msg(tool_use("set_spending_limits", {"test_budget": 24000,
                                                                                "reason": "v2 GNC needs stands"}))]}
            org, mem, disp, client, store = make_org(tmp, scripts)
            org.limits = SpendingLimits(store, org.gate.config, lambda: 4_000_000.0)
            org.run_cycle(900, "cadence", [], run_ceo=True)
            self.assertEqual(org.gate.config.test_budget, 24000)
            self.assertTrue(any("Spending limits changed" in m["body"] for m in mem.messages_for("engineering")))


class TestSupervisors(unittest.TestCase):
    def test_build_from_fleet(self):
        from groundseg.agent.supervisors import build_supervisors
        assets = [{"assembly_id": "asm-1", "label": "sat", "node_id": "leo_return", "health": 0.9},
                  {"assembly_id": "asm-2", "label": "hull", "node_id": "leo_return", "health": 0.8},
                  {"assembly_id": "asm-3", "label": "lv", "node_id": "earth_wallops", "health": 1.0},
                  {"assembly_id": "asm-4", "label": "tug", "node_id": "leo_return", "in_transit": True, "health": 1.0},
                  {"assembly_id": "asm-5", "label": "wreck", "node_id": "sso_polar", "health": 0.01}]
        sups = build_supervisors(assets)
        self.assertEqual(sorted(sups), ["flt:asm-4", "sup:leo_return"])
        self.assertEqual(sups["sup:leo_return"].scope_assets, frozenset({"asm-1", "asm-2"}))

    def test_supervisor_scope_enforced_and_reports(self):
        from groundseg.agent.supervisors import node_supervisor
        with tempfile.TemporaryDirectory() as tmp:
            sup = node_supervisor("leo_return", [{"assembly_id": "asm-1", "label": "sat"}])
            scripts = {"YOUR DEPARTMENT: Orbit Supervisor leo_return": [
                msg(tool_use("execute_routine", {"actions": [{"kind": "set_policy", "assembly_id": "asm-9",
                                                               "duty_cycle": 0.5}], "rationale": "r"}, 0)),
                msg(tool_use("execute_routine", {"actions": [{"kind": "set_policy", "assembly_id": "asm-1",
                                                               "duty_cycle": 0.5}], "rationale": "cool"}, 1)),
                msg(tool_use("post_memo", {"to": "ops", "body": "asm-1 health 0.9, 300 K"}, 2)),
                msg(tool_use("finish", {"report": "ok"}, 3))]}
            org, mem, disp, client, store = make_org(tmp, scripts)
            org.departments[sup.key] = sup
            org.run_cycle(700, "cadence", [sup.key], run_ceo=False)
            self.assertEqual(len(disp.calls), 1)                  # out-of-scope batch refused
            self.assertEqual(disp.calls[0][2][0]["assembly_id"], "asm-1")
            self.assertTrue(any("asm-1 health" in m["body"] for m in mem.messages_for("ops")))
            self.assertNotIn(sup.key, org._core_keys())


class TestSiteManagers(unittest.TestCase):
    def test_spaceport_manager_and_local_first(self):
        from groundseg.agent.supervisors import build_supervisors
        assets = [{"assembly_id": "asm-3", "label": "lv", "node_id": "earth_wallops", "health": 1.0},
                  {"assembly_id": "asm-1", "label": "sat", "node_id": "leo_return", "health": 0.9}]
        sups = build_supervisors(assets, home_node="earth_wallops")
        self.assertIn("sup:earth_wallops", sups)
        self.assertEqual(sups["sup:earth_wallops"].scope_assets, frozenset({"asm-3"}))
        self.assertIn("CONTROL LOCALLY FIRST", sups["sup:leo_return"].mission)
        self.assertIn("site_report", sups["sup:leo_return"].read_tools)

    def test_site_report_never_raises(self):
        from groundseg.agent.supervisors import site_tools
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            st = SimpleNamespace(store=store, tick=lambda: 10, pulse=lambda: {"cash": 5.0},
                                 asset_latest=lambda: {"asm-1": {"assembly_id": "asm-1", "node_id": "leo_return",
                                                                  "health": 0.9}},
                                 catalog=lambda: {}, receipts=lambda s, limit=50: [])
            tool = site_tools(st)[0]
            out = tool.handler({"node": "leo_return"})
            self.assertEqual(out["assets"][0]["assembly_id"], "asm-1")
            self.assertEqual(out["money"]["cash"], 5.0)
            self.assertIn("error", tool.handler({}))


class TestAutopilot(unittest.TestCase):
    def _runner(self, tmp, handoff_items, repair_rows):
        from groundseg.agent.runner import OrgRunner
        r = OrgRunner.__new__(OrgRunner)
        r.handoff = SimpleNamespace(pending=lambda: handoff_items)
        r.repair = SimpleNamespace(plan=lambda: repair_rows)
        calls = []
        r.org = SimpleNamespace(lock=threading.RLock(),
                                execute=lambda cid, dept, acts, why, tick: calls.append((dept, acts, why)) or {"status": "queued"})
        r.gate = SimpleNamespace(stopped=lambda: False)
        return r, calls

    def test_autopilot_runs_handoffs_and_repairs_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            items = [{"type": "deploy_kit", "kit_id": "kit-1",
                      "steps": [{"owner": "launch", "action": {"kind": "deploy_kit", "kit_id": "kit-1", "label": "a"}}],
                      "followups": [{"owner": "ops", "action": {"kind": "set_policy", "assembly_id": "<created>"}}]},
                     {"type": "bind", "assembly_id": "asm-2",
                      "steps": [{"owner": "ops", "action": {"kind": "launch_transit", "assembly_id": "asm-2"}}]}]
            rows = [{"assembly_id": "asm-3", "health": 0.6, "ready": True,
                     "action": {"kind": "repair_assembly", "assembly_id": "asm-3"}},
                    {"assembly_id": "asm-4", "health": 0.9, "ready": True,
                     "action": {"kind": "repair_assembly", "assembly_id": "asm-4"}}]
            r, calls = self._runner(tmp, items, rows)
            r._autopilot(100)
            kinds = [a["kind"] for _, acts, _ in calls for a in acts]
            self.assertEqual(kinds, ["deploy_kit", "repair_assembly"])   # no placeholders, no non-routine kinds, healthy skipped
            self.assertTrue(all(d == "autopilot" for d, _, _ in calls))
            r._autopilot(105)
            self.assertEqual(len(calls), 2)                               # deduped within 15 ticks
            r._autopilot(120)
            self.assertEqual(len(calls), 4)


class TestThermalReflexNeverRaises(unittest.TestCase):
    def test_reflex_skips_when_duty_already_lower(self):
        from groundseg.agent.runner import OrgRunner
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.sqlite3")
            store.conn.execute("INSERT INTO outbox(idempotency_key, created_tick, intent, actions, status, created_at) "
                               "VALUES ('k1', 1, 'ops', ?, 'queued', 0)",
                               (json.dumps([{"kind": "set_policy", "assembly_id": "asm-1", "duty_cycle": 0.3}]),))
            r = OrgRunner.__new__(OrgRunner)
            r.store = store
            sent = []
            r.state = SimpleNamespace(asset_latest=lambda: {
                "asm-1": {"node_id": "leo_return", "bus_temp_k": 342, "health": 0.5},
                "asm-2": {"node_id": "leo_return", "bus_temp_k": 342, "health": 0.5}})
            r.gate = SimpleNamespace(stopped=lambda: False,
                                     check=lambda acts, ctx, why: SimpleNamespace(approved=True, to_dict=lambda: {}))
            r.gate_context = lambda x: None
            r.dispatcher = SimpleNamespace(dispatch=lambda *a: sent.append(a[2]))
            r.memory = SimpleNamespace(record_decision=lambda *a, **k: None)
            out = r._reflex(5)
            self.assertEqual([a["assembly_id"] for a in out], ["asm-2"])   # asm-1 already at 0.3 < 0.5


class TestDutyRaiseOwnership(unittest.TestCase):
    def test_only_ops_may_raise_recent_cut(self):
        with tempfile.TemporaryDirectory() as tmp:
            raise_act = [{"kind": "set_policy", "assembly_id": "asm-1", "duty_cycle": 0.5}]
            scripts = {"YOUR DEPARTMENT: Orbit Supervisor leo_return": [
                msg(tool_use("execute_routine", {"actions": raise_act, "rationale": "r"}, 0)),
                msg(tool_use("finish", {"report": "ok"}, 1))]}
            org, mem, disp, client, store = make_org(tmp, scripts)
            store.conn.execute("INSERT INTO outbox(idempotency_key, created_tick, intent, actions, status, created_at) "
                               "VALUES ('k1', 695, 'cut', ?, 'queued', 0)",
                               (json.dumps([{"kind": "set_policy", "assembly_id": "asm-1", "duty_cycle": 0.3}]),))
            from groundseg.agent.supervisors import node_supervisor
            sup = node_supervisor("leo_return", [{"assembly_id": "asm-1", "label": "sat"}])
            org.departments[sup.key] = sup
            org.run_cycle(700, "cadence", [sup.key], run_ceo=False)
            self.assertEqual(disp.calls, [])                       # raise refused for a non-owner
            self.assertIsNone(org._recent_lower_duty("asm-1", 0.2, 700))   # a further cut is always allowed


class TestPrecheckHook(unittest.TestCase):
    def test_precheck_blocks_before_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            org, mem, disp, client, store = make_org(tmp, {})
            org.precheck = lambda acts: ["launch_transit from leo_return needs fuel_t > 0"]
            with org.lock:
                res = org.execute("c1", "launch", [{"kind": "set_policy", "assembly_id": "a", "duty_cycle": 0.5}], "r", 10)
            self.assertEqual(res["status"], "rejected_by_precheck")
            self.assertEqual(disp.calls, [])


class TestAutopilotRespectsRepack(unittest.TestCase):
    def test_repacked_kit_is_not_redeployed(self):
        from groundseg.agent.runner import OrgRunner
        r = OrgRunner.__new__(OrgRunner)

        class St:
            def tick(self):
                return 5600

        class Store:
            def receipts_since(self, t):
                return [{"summary": "repacked 'sunsat-g1-pilot' (asm-46202) into kit kit-46230 (7.8t) at leo_return"}]

        class H:
            def pending(self):
                return [{"type": "deploy_kit", "kit_id": "kit-46230",
                         "steps": [{"action": {"kind": "deploy_kit", "kit_id": "kit-46230", "label": "x"}}]},
                        {"type": "deploy_kit", "kit_id": "kit-1",
                         "steps": [{"action": {"kind": "deploy_kit", "kit_id": "kit-1", "label": "y"}}]}]
        r.state, r.store, r.handoff, r.repair = St(), Store(), H(), None
        kits = [a["kit_id"] for _, acts in r._autopilot_actions() for a in acts]
        self.assertEqual(kits, ["kit-1"])


class TestTrimSell(unittest.TestCase):
    def test_sell_quantity_trimmed_down(self):
        from groundseg.agent.runner import _trim_sell
        self.assertEqual(_trim_sell({"kind": "post_market_order", "side": "sell", "quantity": 1.957})["quantity"], 1.956)
        self.assertEqual(_trim_sell({"kind": "post_market_order", "side": "buy", "quantity": 1.957})["quantity"], 1.957)
        self.assertEqual(_trim_sell({"kind": "spot_trade", "quantity": 1.957})["quantity"], 1.957)
