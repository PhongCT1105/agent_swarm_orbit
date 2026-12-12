"""Turn repeated lessons into decisions, and known lessons into pre-dispatch code checks.

* ``recurring_lessons(store)`` clusters the active ``agent_lessons`` rows that say the same thing (content-token
  overlap or difflib ratio, plus a few canonical topics whose wording drifts too much for token overlap, such as
  the rolling per-hour spending cap). Each cluster with two or more members comes back with one concrete CEO
  decision, so a lesson written four times turns into one decision for the CEO to make.
* ``escalation_text(store)`` is the short prompt block for the CEO cycle (empty when nothing recurs).
* ``check_actions(actions, state)`` holds precondition rules taken from known lessons. It returns readable block
  reasons (an empty list means OK) and never raises.

Everything here is read-only: no game actions, no writes to the store.
"""
from __future__ import annotations

import difflib
import math
import re
from typing import Any, Iterable, Optional

ESCALATION_MAX_CHARS = 499
PROPELLANTS = ("lox", "lh2", "lch4", "rp1", "xenon")

# Canonical topics. Lessons on the same topic cluster even when their wording differs.
# Each: key, regex over lowercased text, summary, suggested CEO decision, short form for the escalation line.
TOPICS: list[dict] = [
    {"key": "spend_cap",
     "rx": r"(per-hour|hourly|hour|rolling(\s+\$?[\d.]+[mk]?)?)\s+(spend(ing)?\s+)?cap\b|spend(ing)?\s+cap",
     "summary": "The rolling per-hour spending cap, not cash, keeps blocking milestone launches and repairs.",
     "decision": "Raise the per-hour cap with set_spending_limits while cash is well above the floor. Otherwise "
                 "re-sequence big buys so the milestone item goes first, and hold repairs and retries until the "
                 "hour window rolls off.",
     "short": "raise per-hour cap via set_spending_limits or re-sequence big buys (milestone first)"},
    {"key": "seco",
     "rx": r"no (explicit )?seco|without (a )?seco|latched throttle\s*=\s*0",
     "summary": "Ascent programs with no latched SECO overshoot to escape.",
     "decision": "Require a passing stand run with a latched SECO (throttle=0 at peri>=145 km and apo>=220 km) "
                 "at realistic payload before any build or launch on that program. Assign Engineering to fix it "
                 "this cycle.",
     "short": "no build/launch on an ascent program until it passes a stand with latched SECO"},
    {"key": "fuel_preflight",
     "rx": r"fuel_t\s*>\s*0|fuel\s*>\s*0\s+preflight|zero fuel",
     "summary": "launch_transit from orbit fails preflight when the vehicle has fuel_t=0.",
     "decision": "Make the fuel_t>0 check binding (lessonrules.check_actions). Ship or refuel propellant in the "
                 "same batch as every orbital launch_transit.",
     "short": "refuel in the same batch before any orbital launch_transit (now a gate check)"},
]
_TOPIC_RE = [(t["key"], re.compile(t["rx"])) for t in TOPICS]
_TOPIC = {t["key"]: t for t in TOPICS}
_TOPIC_RANK = {t["key"]: i for i, t in enumerate(TOPICS)}

_STOP = set("""a an the and or of to in on at for is are was were be been it its with as by from that this these
those than then not no any per has have had more once only about each every can into so but if do does did don
when while which who what there their them they we our us you your will would should must need needs""".split())


# ------------------------------------------------------------------ lessons
def _rows(store: Any) -> list[dict]:
    """Active lessons as dicts. Accepts AgentMemory (.lessons()), Store (.conn) or a sqlite3 connection."""
    if store is None:
        return []
    if hasattr(store, "lessons") and callable(store.lessons):
        return [{"id": int(l.id), "text": str(l.text or ""), "created_tick": l.created_tick}
                for l in store.lessons()]
    conn = getattr(store, "conn", store)
    rows = conn.execute("SELECT id, text, created_tick FROM agent_lessons WHERE active=1 ORDER BY id ASC").fetchall()
    out = []
    for r in rows:
        try:
            out.append({"id": int(r["id"]), "text": str(r["text"] or ""), "created_tick": r["created_tick"]})
        except (TypeError, IndexError):
            out.append({"id": int(r[0]), "text": str(r[1] or ""), "created_tick": r[2]})
    return out


def _tokens(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9_]+(?:-[a-z0-9]+)*", text.lower()):
        if w in _STOP or len(w) < 2 or re.fullmatch(r"[\d.]+", w):
            continue
        if len(w) > 4:
            w = re.sub(r"(ing|ed|es|s)$", "", w)
        out.add(w)
    return out


def _topics(text: str) -> set[str]:
    low = text.lower()
    return {k for k, rx in _TOPIC_RE if rx.search(low)}


def similarity(a: str, b: str) -> float:
    """Text similarity in [0, 1]: the larger of the content-token overlap coefficient and difflib's ratio."""
    ta, tb = _tokens(a), _tokens(b)
    overlap = len(ta & tb) / min(len(ta), len(tb)) if ta and tb else 0.0
    ratio = difflib.SequenceMatcher(None, a.lower(), b.lower(), autojunk=False).ratio()
    return max(overlap, ratio)


def _first_sentence(text: str, limit: int = 160) -> str:
    s = re.split(r"(?<=[.!?])\s+", text.strip(), maxsplit=1)[0]
    return s if len(s) <= limit else s[:limit - 3].rstrip() + "..."


def recurring_lessons(store: Any, sim: float = 0.55) -> list[dict]:
    """Clusters of two or more active lessons that say the same thing.

    Returns ``[{ids, count, summary, suggested_decision, short_decision, topic, ticks}]``, largest cluster
    first. Two lessons link when ``similarity`` >= ``sim`` or when they share a canonical topic. Linking is single-linkage.
    Never raises: returns [] on any failure."""
    try:
        rows = [r for r in _rows(store) if r["text"].strip()]
    except Exception:
        return []
    n = len(rows)
    if n < 2:
        return []
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    topics = [_topics(r["text"]) for r in rows]
    for i in range(n):
        for j in range(i + 1, n):
            if (topics[i] & topics[j]) or similarity(rows[i]["text"], rows[j]["text"]) >= sim:
                parent[find(i)] = find(j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)

    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda i: rows[i]["id"])
        ids = [rows[i]["id"] for i in members]
        shared = set.intersection(*(topics[i] for i in members)) or set().union(*(topics[i] for i in members))
        topic = min(shared, key=lambda k: _TOPIC_RANK[k]) if shared else None
        if topic:
            summary, decision, short = _TOPIC[topic]["summary"], _TOPIC[topic]["decision"], _TOPIC[topic]["short"]
        else:
            latest = rows[members[-1]]["text"]
            summary = _first_sentence(latest)
            decision = (f"Turn L{ids[-1]} into a standing rule (a gate check or a playbook step) and assign an "
                        f"owner this cycle. Then retire the duplicates "
                        f"{', '.join('L%d' % i for i in ids[:-1])}.")
            short = f"make L{ids[-1]} a standing rule, retire duplicates"
        out.append({"ids": ids, "count": len(ids), "summary": summary, "suggested_decision": decision,
                    "short_decision": short, "topic": topic,
                    "ticks": [rows[i]["created_tick"] for i in members]})
    out.sort(key=lambda c: (-c["count"], _TOPIC_RANK.get(c["topic"], len(TOPICS)), -max(c["ids"])))
    return out


def escalation_text(store: Any, sim: float = 0.55) -> str:
    """``'RECURRING LESSONS (decide this cycle): ...'`` (under 500 chars), or ``''`` when nothing recurs."""
    try:
        clusters = recurring_lessons(store, sim)
        if not clusters:
            return ""
        head = "RECURRING LESSONS (decide this cycle): "
        parts = []
        for c in clusters:
            shown = c["ids"] if len(c["ids"]) <= 6 else c["ids"][:5]
            ids = ",".join(f"L{i}" for i in shown) + (f",+{len(c['ids']) - 5} more" if len(c["ids"]) > 6 else "")
            what = c["topic"].replace("_", " ") if c["topic"] else _first_sentence(c["summary"], 70)
            parts.append(f"[{ids}] {what}: {c['short_decision']}")
        budget = ESCALATION_MAX_CHARS - len(head)
        body = ""
        for k, p in enumerate(parts):
            sep = " | " if body else ""
            more = f" (+{len(parts) - k - 1} more)" if k + 1 < len(parts) else ""
            if len(body) + len(sep) + len(p) + len(more) <= budget or not body:
                body += sep + (p if len(sep) + len(p) + len(more) <= budget else p[:budget - len(more) - 3] + "...")
                continue
            body += f" (+{len(parts) - k} more)"  # the reserve held by the previous item guarantees it fits
            break
        return (head + body)[:ESCALATION_MAX_CHARS]
    except Exception:
        return ""


# ------------------------------------------------------------ action rules
def _num(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _on_earth(node: Any) -> bool:
    n = str(node or "")
    return n == "earth" or n.startswith("earth_")


def _call(state: Any, name: str) -> Any:
    try:
        fn = getattr(state, name, None)
        return fn() if callable(fn) else None
    except Exception:
        return None


def _fuel(asset: dict, snap_assets: dict, aid: str) -> Optional[float]:
    f = _num(asset.get("fuel_t")) if isinstance(asset, dict) else None
    if f is not None:
        return f
    sa = snap_assets.get(aid) if isinstance(snap_assets, dict) else None
    if isinstance(sa, dict):
        vals = [_num(sa.get(f"fuel_{p}_t")) for p in PROPELLANTS]
        vals = [v for v in vals if v is not None]
        if vals:
            return sum(vals)
    return None


def _requested_propellants(action: dict) -> list[str]:
    out = []
    for p in PROPELLANTS:
        v = _num(action.get(f"{p}_tonnes"))
        if v is not None and v > 0:
            out.append(p)
    return out


def check_actions(actions: Iterable[dict], state: Any) -> list[str]:
    """Block reasons for ``actions`` from rules taken from known lessons. An empty list means OK.

    Rules (each skips when the facts it needs are unknown):
      (a) launch_transit from a non-Earth node needs the assembly's fuel_t > 0, unless an earlier
          refuel_assembly for that assembly in the same batch passes its own check;
      (b) set_policy duty_cycle must be a number in [0, 1];
      (c) refuel_assembly at an orbital node needs propellant there: the requested commodities in node
          inventory, or a co-located from_assembly_id that has fuel.
      (d) spot_trade works only at Earth spaceports; off Earth, trade with players instead.
    Never raises."""
    reasons: list[str] = []
    try:
        acts = [a for a in (actions or []) if isinstance(a, dict)]
    except Exception:
        return reasons
    assets = _call(state, "asset_latest")
    assets = assets if isinstance(assets, dict) else {}
    snap = _call(state, "cached_snapshot")
    snap = snap if isinstance(snap, dict) else {}
    snap_assets = snap.get("assemblies") if isinstance(snap.get("assemblies"), dict) else {}
    inventories = snap.get("inventories") if isinstance(snap.get("inventories"), dict) else None

    def node_of(aid: str) -> Optional[str]:
        a = assets.get(aid)
        if isinstance(a, dict) and a.get("node_id") and not a.get("in_transit"):
            return str(a["node_id"])
        sa = snap_assets.get(aid)
        if isinstance(sa, dict) and sa.get("node_id") and not sa.get("in_transit"):
            return str(sa["node_id"])
        return None

    refueled: set[str] = set()
    for idx, a in enumerate(acts):
        try:
            kind = a.get("kind")
            tag = f"action {idx} ({kind})"
            if kind == "set_policy" and "duty_cycle" in a:
                d = _num(a.get("duty_cycle"))
                if d is None or not 0.0 <= d <= 1.0:
                    reasons.append(f"{tag}: duty_cycle {a.get('duty_cycle')!r} for {a.get('assembly_id')} is "
                                   f"outside [0, 1]")
            elif kind == "refuel_assembly":
                aid = str(a.get("assembly_id") or "")
                node = node_of(aid)
                if not aid or node is None or _on_earth(node):
                    refueled.add(aid)
                    continue
                block = None
                src = a.get("from_assembly_id")
                if src:
                    src_node = node_of(str(src))
                    src_fuel = _fuel(assets.get(str(src)) or {}, snap_assets, str(src))
                    if src_node is not None and src_node != node:
                        block = (f"{tag}: source {src} is at {src_node}, not co-located with {aid} at {node}")
                    elif src_fuel is not None and src_fuel <= 0:
                        block = f"{tag}: source {src} has no propellant (fuel_t=0) to refuel {aid} at {node}"
                elif inventories is not None:
                    inv = inventories.get(node) if isinstance(inventories.get(node), dict) else {}
                    wanted = _requested_propellants(a) or list(PROPELLANTS)
                    have = [p for p in wanted if (_num(inv.get(p)) or 0.0) > 0]
                    missing = [p for p in wanted if p not in have]
                    if (_requested_propellants(a) and missing) or not have:
                        block = (f"{tag}: no {'/'.join(missing or wanted)} in inventory at {node} to refuel {aid}. "
                                 f"Ship propellant there first or refuel from a co-located assembly "
                                 f"(from_assembly_id)")
                if block:
                    reasons.append(block)
                else:
                    refueled.add(aid)
            elif kind == "spot_trade" and a.get("node_id") and not _on_earth(a.get("node_id")):
                reasons.append(f"{tag}: the NPC spot market exists only at Earth spaceports, not at "
                               f"{a.get('node_id')}. There, buy from players with post_market_order (side buy), "
                               f"buy_depot_fuel, or propose_p2p_contract; or carry the propellant up from Earth")
            elif kind == "launch_transit":
                aid = str(a.get("assembly_id") or "")
                node = node_of(aid)
                if not aid or node is None or _on_earth(node) or aid in refueled:
                    continue
                fuel = _fuel(assets.get(aid) or {}, snap_assets, aid)
                if fuel is not None and fuel <= 0:
                    reasons.append(f"{tag}: {aid} at {node} has fuel_t=0. Preflight rejects zero-fuel vehicles "
                                   f"even for parachute-only returns. Put a refuel_assembly (about 1 t) for it "
                                   f"earlier in the same batch")
        except Exception:  # a broken rule must never block or crash dispatch; skip that action
            continue
    return reasons


# ------------------------------------------------------------------- tools
def lessonrule_tools(ctx: Any) -> list:
    """ToolSpec ``recurring_lessons`` for the planner. ``ctx`` needs ``.store`` (and has ``.state``)."""
    from .tools import ToolSpec, _schema, _wrap

    def run(args: dict) -> dict:
        s = args.get("sim", 0.55)
        sim = _num(s)
        sim = 0.55 if sim is None else min(0.95, max(0.3, sim))
        clusters = recurring_lessons(ctx.store, sim)
        return {"clusters": clusters, "escalation": escalation_text(ctx.store, sim)}

    return [ToolSpec("recurring_lessons",
                     "Active lessons that were written more than once (same text or same topic, such as the "
                     "per-hour spending cap), clustered. Each cluster has the lesson ids, a summary and one "
                     "concrete CEO decision. Decide recurring items this cycle instead of writing the lesson "
                     "again. Read-only.",
                     _schema({"sim": {"type": "number", "description": "Text-similarity threshold, 0.3-0.95 "
                                                                       "(default 0.55)."}}),
                     _wrap(run))]
