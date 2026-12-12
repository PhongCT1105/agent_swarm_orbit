"""Ground Segment CLI:  python -m groundseg <command> ...

  ingest                      run the WS stream ingestor + market poller (read-only, $0)
  daemon [--live]             run the control daemon (dry-run unless --live)
  status                      DB health, cursor, latest pulse, recent receipts/flights
  azimuth <spaceport> <node>  launch azimuth solution
  transfer <from> <to> [--tick N --window W]   porkchop transfer plan (tof_hours)
  twin [--target node --seed S --wind W]       one local RK4 flight of the bound software
  sweep [--seeds N]           Monte Carlo dispersion sweep (local, $0)
  validate                    VM-subset compile check of every flightsw/*.py
  qualify --i-accept-2000-usd-fee   ONE metered HITL flight run (never auto-retried)
  agent run [--live] [--iters N]    autonomous swarm organization (dry-run unless --live)
  agent status|journal|lessons|org  inspect the organization
  agent signals|safety|budget|launch  signal feed, circuit breakers, budget advice, launch history
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import logging
import sys
from pathlib import Path

from .config import ROOT, load_config

FIXTURES = ROOT / "tests" / "fixtures"
SW = Path(__file__).resolve().parent / "flightsw"


def _catalog(store=None):
    if store is not None:
        snap = store.latest_snapshot("state_snapshots", "catalog")
        if snap:
            return snap["data"]
    return json.loads((FIXTURES / "catalog_tick426.json").read_text())


def _blueprint(store, bp_id="bp_starter_lifter_mk1"):
    if store is not None:
        snap = store.latest_snapshot("state_snapshots", "telemetry_compact")
        if snap and bp_id in (snap["data"].get("blueprints") or {}):
            return snap["data"]["blueprints"][bp_id]
    return json.loads((FIXTURES / "bp_starter_lifter_mk1.json").read_text())


def _spaceport(cat, sp_id):
    for s in cat["earth_spaceports"]:
        if s["id"] == sp_id:
            return s
    raise SystemExit(f"unknown spaceport {sp_id}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="groundseg")
    ap.add_argument("--db", default=None)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ingest")
    d = sub.add_parser("daemon")
    d.add_argument("--live", action="store_true")
    d.add_argument("--iters", type=int, default=None)
    sub.add_parser("status")
    a = sub.add_parser("azimuth")
    a.add_argument("spaceport")
    a.add_argument("node")
    t = sub.add_parser("transfer")
    t.add_argument("src")
    t.add_argument("dst")
    t.add_argument("--tick", type=int, default=None)
    t.add_argument("--window", type=int, default=60)
    tw = sub.add_parser("twin")
    tw.add_argument("--spaceport", default="earth_vandenberg")
    tw.add_argument("--target", default="leo_return")
    tw.add_argument("--seed", type=int, default=None)
    tw.add_argument("--wind", type=float, default=0.0)
    sw = sub.add_parser("sweep")
    sw.add_argument("--spaceport", default="earth_vandenberg")
    sw.add_argument("--target", default="leo_return")
    sw.add_argument("--seeds", type=int, default=25)
    sub.add_parser("validate")
    q = sub.add_parser("qualify")
    q.add_argument("--target", default="leo_return")
    q.add_argument("--blueprint", default="bp_starter_lifter_mk1")
    q.add_argument("--i-accept-2000-usd-fee", dest="accept", action="store_true")
    ag = sub.add_parser("agent")
    ag.add_argument("action", choices=["run", "status", "journal", "lessons", "org", "signals", "safety", "budget", "launch"])
    ag.add_argument("--live", action="store_true")
    ag.add_argument("--iters", type=int, default=None)
    ag.add_argument("--n", type=int, default=20)
    fl = sub.add_parser("fleet", help="tool layer for Nenya-run SpaceY agents")
    fl.add_argument("fleet_cmd", choices=["brief", "tools", "tool", "act", "memo", "lesson", "reflex"])
    fl.add_argument("rest", nargs="*")
    fl.add_argument("--why", default="")
    fl.add_argument("--live", action="store_true")
    fl.add_argument("--approved", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")

    if args.cmd in ("azimuth", "transfer", "twin", "sweep", "validate"):
        return _offline(args)
    if args.cmd == "fleet" and not args.db and not os.environ.get("GROUNDSEG_DB"):
        # SpaceY's telemetry lives here; the default groundseg.sqlite3 may hold another company's stream.
        os.environ["GROUNDSEG_DB"] = str(Path(__file__).resolve().parents[1] / "data" / "spacey.sqlite3")

    from .db import Store
    cfg = load_config(args.db)
    store = Store(cfg.db_path)
    if args.cmd == "ingest":
        from .ingestor import StreamIngestor
        ing = StreamIngestor(cfg, store)
        try:
            asyncio.run(ing.run())
        except KeyboardInterrupt:
            pass
        return 0
    if args.cmd == "daemon":
        from .daemon.control import ControlDaemon
        ControlDaemon(cfg, store, live=args.live).run(max_iters=args.iters)
        return 0
    if args.cmd == "status":
        pulse = store.latest_pulse() or {}
        print(json.dumps({
            "cursor": store.cursor(), "counts": store.counts(), "heartbeat": store.get_meta("ingestor_heartbeat"),
            "tick": pulse.get("tick"), "cash": pulse.get("cash"), "debt": pulse.get("credit_debt"),
            "weather": (pulse.get("home_weather") or {}).get("clearance"),
            "assemblies": [(x.get("assembly_id"), x.get("label"), x.get("node_id"), x.get("in_transit"))
                           for x in pulse.get("assemblies") or []],
            "recent_receipts": [(r["tick"], r["ok"], r["summary"]) for r in store.receipts_since((pulse.get("tick") or 0) - 50)][-10:],
            "flights": store.flights(limit=5), "daemon": store.get_meta("daemon_report"),
        }, indent=1, default=str))
        return 0
    if args.cmd == "agent":
        return _agent(args, cfg, store)
    if args.cmd == "fleet":
        from .agent.fleet import main as fleet_main
        return fleet_main(args, cfg, store)
    if args.cmd == "qualify":
        if not args.accept:
            raise SystemExit("Refusing: a HITL flight run costs $2,000. Re-run with --i-accept-2000-usd-fee.")
        from .astro.launch import solve_azimuth
        from .client import SpaceRaceClient
        cat = _catalog(store)
        home = (store.latest_snapshot("state_snapshots", "telemetry_compact") or {}).get("data", {}).get("home_spaceport_id", "earth_vandenberg")
        az = solve_azimuth(_spaceport(cat, home), args.target)
        body = {"blueprint_id": args.blueprint, "phase": "ascent", "spaceport_id": home,
                "launch_azimuth_deg": az.launch_azimuth_deg, "script": (SW / "ascent.py").read_text(),
                "booster_script": (SW / "booster_landing.py").read_text()}
        res = SpaceRaceClient(cfg).test_stand_flight(body)
        store.snapshot("state_snapshots", None, "hitl_flight", {"request": {k: v for k, v in body.items() if "script" not in k}, "result": res})
        print(json.dumps(res, indent=1)[:6000])
        return 0
    return 1


def _agent(args, cfg, store) -> int:
    from .agent.memory import AgentMemory
    from .agent.org import CEO_LLM_CAP_USD, DEPARTMENTS
    mem = AgentMemory(store)
    if args.action == "run":
        from .agent.runner import OrgRunner
        OrgRunner(cfg, store, live=args.live).run(iters=args.iters)
        return 0
    if args.action == "status":
        from .agent.gate import GateConfig
        pulse = store.latest_pulse() or {}
        print(json.dumps({
            "tick": pulse.get("tick"), "cash": pulse.get("cash"), "kill_switch": GateConfig().stop_file.exists(),
            "llm_spend_usd": round(mem.llm_spend_total(), 2),
            "llm_by_department": {d.key: round(mem.department_llm_spend(d.key), 2) for d in DEPARTMENTS}
            | {"ceo": round(mem.department_llm_spend("ceo"), 2)},
            "budgets": {d.key: mem.department_budget(d.key) for d in DEPARTMENTS},
            "pending_proposals": len(mem.proposals(status="proposed")),
            "outbox": [dict(r) for r in store.conn.execute(
                "SELECT status, COUNT(*) n FROM outbox GROUP BY status").fetchall()],
            "last_cycles": mem.cycle_reports(3),
        }, indent=1, default=str))
        return 0
    if args.action == "journal":
        for d in reversed(mem.recent_decisions(args.n)):
            v = d.get("verdict") or {}
            print(f"[{d.get('tick')}] {d.get('cycle_id')} {d.get('status'):>16} est=${v.get('est_cost', 0):,.0f} "
                  f"{[a.get('kind') for a in d.get('actions') or []]} {('REJECT: ' + '; '.join(v.get('reasons') or [])) if not v.get('approved', True) else ''}")
            print(f"      why: {(d.get('rationale') or '')[:200]}")
        for p in mem.proposals(limit=args.n):
            print(f"proposal #{p['id']} [{p['department']}] {p['status']}: {p['title']} est=${p['est_cost']:,.0f} {p.get('status_note', '')}")
        return 0
    if args.action == "lessons":
        for l in mem.lessons():
            print(f"#{l.id} {l.text}\n    evidence: {l.evidence}")
        return 0
    if args.action in ("signals", "safety", "budget", "launch"):
        from .agent.state import GameState
        from .client import SpaceRaceClient
        st = GameState(store, SpaceRaceClient(cfg))
        if args.action == "signals":
            from .agent.signals import SignalDetector
            det = SignalDetector(st, store)
            det.scan(st.tick())
            out = det.recent(limit=args.n)
        elif args.action == "safety":
            from .agent.safety import SafetyLayer
            lay = SafetyLayer(store, mem, st)
            out = {"status": lay.status(st.tick()).to_dict(), "reconcile": lay.reconcile((st.tick() or 0) - 100)}
        elif args.action == "budget":
            from .agent.strategy import BudgetStrategist
            out = BudgetStrategist(st, mem, store).recommend(st.tick())
        else:
            from .agent.launch import LaunchPlanner
            lp = LaunchPlanner(st)
            out = {"window": lp.window(), "history": lp.history(), "stowed_kits": lp.kits()}
        print(json.dumps(out, indent=1, default=str))
        return 0
    if args.action == "org":
        for d in DEPARTMENTS:
            print(f"{d.name} [{d.key}] effort={d.effort} every {d.cadence_ticks} ticks, petty=${d.petty_cash_per_cycle:,.0f}, "
                  f"LLM cap ${d.llm_cap_usd:.0f}\n   mission: {d.mission}\n   owns: {', '.join(sorted(d.owned_actions)) or '-'}")
        print(f"CEO / Capital Committee: effort=high, LLM cap ${CEO_LLM_CAP_USD:.0f}")
        return 0
    return 1


def _offline(args) -> int:
    from .astro.kepler import load_ephemeris
    from .astro.launch import solve_azimuth
    cat = _catalog()
    if args.cmd == "azimuth":
        print(json.dumps(solve_azimuth(_spaceport(cat, args.spaceport), args.node).as_dict(), indent=1))
    elif args.cmd == "transfer":
        from .astro.transfer import porkchop
        tick = args.tick if args.tick is not None else int(cat.get("tick", 0))
        p = porkchop(load_ephemeris(cat), args.src, args.dst, tick, args.window, tick_step=max(1, args.window // 40))
        print(json.dumps(p.as_dict() if p else None, indent=1))
    elif args.cmd == "validate":
        from .twin.vm import validate
        bad = 0
        for f in sorted(SW.glob("*.py")):
            if f.name == "__init__.py":
                continue
            entry = "step_site" if f.name.startswith("site_") else "step"
            probs = validate(f.read_text(), entry)
            print(f"{f.name}: {'OK' if not probs else probs}  ({len(f.read_bytes())} B)")
            bad += bool(probs)
        return 1 if bad else 0
    elif args.cmd in ("twin", "sweep"):
        from .twin.rk4 import FlightSim, SimConfig, Vehicle
        from .twin.vm import load_program
        sp = _spaceport(cat, args.spaceport)
        az = solve_azimuth(sp, args.target).launch_azimuth_deg
        bp = _blueprint(None)
        if args.cmd == "twin":
            r = FlightSim(Vehicle.from_blueprint(bp), SimConfig(sp, az, seed=args.seed, live_wind_shear_ms=args.wind)) \
                .run_ascent(load_program((SW / "ascent.py").read_text()), load_program((SW / "booster_landing.py").read_text()))
            print(json.dumps({"azimuth": az, "outcome": r.outcome, "diagnostic": r.diagnostic, "peak_q": r.peak_q_pa,
                              "peak_g": r.peak_g, "s2_left_t": r.propellant_remaining_t, "events": r.events,
                              "booster": r.booster and {"outcome": r.booster.outcome, "diag": r.booster.diagnostic}}, indent=1))
        else:
            from .twin.sweep import sweep_ascent
            res = sweep_ascent(bp, sp, az, (SW / "ascent.py").read_text(), (SW / "booster_landing.py").read_text(),
                               seeds=range(args.seeds), winds=(0.0, 15.0, 35.0, 52.0))
            res.pop("rows")
            print(json.dumps(res, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
