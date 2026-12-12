"""Tool layer for SpaceY agents run by Nenya (Durable Intelligence).

Nenya runs the agents (Claude Code sessions, a team with a lead, scheduled duties, rules,
holds for a human Go Ahead, undo/rewind). This module is what those agents call:

    python -m groundseg fleet brief <role>            situation + role mission + targeted lessons + memos
    python -m groundseg fleet tools <role>            read tools this role may use
    python -m groundseg fleet tool <name> ['{json}']  run one read tool
    python -m groundseg fleet act <role> '<json actions>' --why "..." [--live] [--approved]
    python -m groundseg fleet memo <role> <to> "<body>"
    python -m groundseg fleet lesson "<text>" "<evidence>"
    python -m groundseg fleet reflex [--live]         deterministic thermal reflex + autopilot, once

Every action still goes through the same ownership check, lesson-derived prechecks, safety layer,
policy gate and idempotent outbox dispatcher as before; nothing here talks to the game directly.
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

from .org import BY_KEY, CEO_READ_TOOLS

# Nenya team roles -> the departments whose missions, owned actions and tools they carry.
ROLES: Dict[str, List[str]] = {
    "ceo": ["review"],
    "ops": ["ops"],
    "launch": ["launch", "engineering", "exploration"],
    "treasury": ["treasury", "bizdev", "market"],
}
HOLD_ABOVE_USD = 150_000.0   # larger single batches need --approved (the human's Go Ahead held in Nenya)


def _runner(cfg: Any, store: Any, live: bool):
    from .runner import OrgRunner
    # The LLM client is unused here: Nenya's agents do the thinking.
    return OrgRunner(cfg, store, live=live, anthropic_client=object())


def _depts(role: str):
    if role not in ROLES:
        raise SystemExit(f"unknown role {role!r}; roles: {', '.join(ROLES)}")
    return [BY_KEY[k] for k in ROLES[role] if k in BY_KEY]


def role_tools(role: str) -> List[str]:
    names: List[str] = list(CEO_READ_TOOLS) if role == "ceo" else []
    for d in _depts(role):
        names += list(d.read_tools)
    return list(dict.fromkeys(names + ["get_action_schema"]))


def owned(role: str) -> set:
    out: set = set()
    for d in _depts(role):
        out |= set(d.owned_actions)
    if role == "ceo":
        out |= {"set_spending_limits"} & {a for d in BY_KEY.values() for a in d.owned_actions}
    return out


def brief(r: Any, role: str) -> str:
    from .lessonindex import lessons_text
    parts = [r.digest(), "", f"=== YOUR ROLE: {role.upper()} ==="]
    for d in _depts(role):
        parts.append(f"- {d.name} [{d.key}]: {d.mission}")
    parts.append(f"You own action kinds: {', '.join(sorted(owned(role))) or '(none: advise by memo)'}")
    parts.append(lessons_text(r.memory, "ceo" if role == "ceo" else ROLES[role][0], limit=8))
    memos = []
    for k in (["ceo"] if role == "ceo" else []) + ROLES[role]:
        memos += r.memory.messages_for(k, limit=5)
    parts.append("Memos to you: " + json.dumps([{x: m.get(x) for x in ("from_dept", "to_dept", "body")}
                                                 for m in memos[:8]], default=str)[:4000])
    return "\n".join(str(p) for p in parts)


def act(r: Any, role: str, actions: List[dict], why: str, approved: bool) -> dict:
    if not isinstance(actions, list) or not actions:
        return {"status": "refused", "reasons": ["actions must be a non-empty JSON list"]}
    mine = owned(role)
    bad = sorted({str(a.get("kind")) for a in actions if not isinstance(a, dict) or a.get("kind") not in mine})
    if bad:
        return {"status": "refused", "reasons": [f"role {role} does not own {bad}; memo the owning role"]}
    est = float(r.estimate_cost(actions) or 0.0)
    if est > HOLD_ABOVE_USD and not approved:
        return {"status": "held", "est_cost": est,
                "reasons": [f"estimated ${est:,.0f} > ${HOLD_ABOVE_USD:,.0f}: ask the human for Go Ahead, then re-run with --approved"]}
    dept = next((k for k in ROLES[role] if any(a.get("kind") in BY_KEY[k].owned_actions for a in actions)), ROLES[role][0])
    tick = r.state.tick()
    with r.org.lock:
        res = r.org.execute(f"nenya{int(time.time())}", dept, actions, f"[nenya:{role}] {why}"[:2000], tick)
    return res if isinstance(res, dict) else {"result": res}


def _check_company(r: Any) -> None:
    pulse = r.store.latest_pulse() or {}
    home = pulse.get("home_spaceport_id")
    if home and home != "earth_wallops":
        raise SystemExit(f"telemetry DB holds another company's stream (home {home}); set GROUNDSEG_DB=data/spacey.sqlite3")


def main(args: Any, cfg: Any, store: Any) -> int:
    r = _runner(cfg, store, live=bool(getattr(args, "live", False)))
    _check_company(r)
    cmd, rest = args.fleet_cmd, list(args.rest or [])
    if cmd == "brief":
        print(brief(r, rest[0] if rest else "ceo"))
    elif cmd == "tools":
        allowed = set(role_tools(rest[0] if rest else "ceo"))
        for n, t in sorted(r.org.read_tools.items()):
            if n in allowed:
                print(f"{n}: {t.description[:160]}")
    elif cmd == "tool":
        if not rest:
            raise SystemExit("usage: fleet tool <name> ['{json}']")
        t = r.org.read_tools.get(rest[0])
        if t is None:
            raise SystemExit(f"no tool {rest[0]!r}; see 'fleet tools <role>'")
        inp = json.loads(rest[1]) if len(rest) > 1 else {}
        with r.org.lock:
            out = t.handler(inp)
        print(json.dumps(out, indent=1, default=str)[:20000])
    elif cmd == "act":
        if len(rest) < 2:
            raise SystemExit("usage: fleet act <role> '<json actions>' --why '...' [--live] [--approved]")
        out = act(r, rest[0], json.loads(rest[1]), args.why or "", bool(args.approved))
        print(json.dumps(out, indent=1, default=str)[:8000])
        return 0 if out.get("status") not in ("refused", "held") and not out.get("_error") else 3
    elif cmd == "memo":
        if len(rest) < 3:
            raise SystemExit("usage: fleet memo <from-role> <to-role-or-dept> '<body>'")
        to = ROLES.get(rest[1], [rest[1]])[0]
        frm = ROLES.get(rest[0], [rest[0]])[0]
        print(json.dumps({"memo_id": r.memory.post_message(frm, to, rest[2][:2000], "nenya")}))
    elif cmd == "lesson":
        if len(rest) < 2:
            raise SystemExit("usage: fleet lesson '<text>' '<evidence>'")
        print(json.dumps({"lesson_id": r.memory.add_lesson(rest[0][:600], rest[1][:600], r.state.tick())}))
    elif cmd == "reflex":
        tick = r.state.tick() or 0
        sent = r._reflex(tick) + r._autopilot(tick)
        print(json.dumps({"tick": tick, "sent": sent}, default=str)[:4000])
    else:
        raise SystemExit(f"unknown fleet command {cmd!r}")
    return 0
