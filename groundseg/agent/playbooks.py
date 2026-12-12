"""Market-shift detection and playbook selection.

Code, not an LLM, watches the world market every few ticks: per sector supply growth, saturation and price
trend (rivals entering or leaving), plus rival progress from the leaderboard. Each PLAYBOOK has entry
conditions scored from that evidence and from what we own. When the best-scoring playbook changes, the runner
wakes Strategy Review and the CEO; the playbook they adopt (set_active_playbook) heads every digest.
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

ACTIVE_KEY = "agent_active_playbook"
RECOMMENDED_KEY = "agent_recommended_playbook"
MATCH_END = 10080


def _macro(store, max_age_ticks: int = 200) -> List[tuple]:
    rows = store.conn.execute("SELECT tick, data FROM market_snapshots WHERE source='macro' ORDER BY rowid DESC "
                              "LIMIT 400").fetchall()
    out = []
    for r in rows:
        try:
            out.append((r["tick"], (json.loads(r["data"]) or {}).get("sectors") or {}))
        except Exception:
            continue
    out.sort(key=lambda x: x[0])
    if not out:
        return []
    last = out[-1][0]
    return [x for x in out if x[0] >= last - max_age_ticks]


def market_shifts(store, window: int = 150) -> dict:
    """Per sector now vs ~window ticks ago: price, saturation, supply growth and a plain-words verdict."""
    snaps = _macro(store, max_age_ticks=window + 50)
    if not snaps:
        return {}
    t1, now = snaps[-1]
    t0, then = min(snaps, key=lambda s: abs(s[0] - (t1 - window)))
    out = {"tick": t1, "window_ticks": t1 - t0, "sectors": {}}
    for sid, s in now.items():
        p = then.get(sid) or {}
        sup1, sup0 = s.get("tick_world_supply") or 0.0, p.get("tick_world_supply") or 0.0
        sat1, sat0 = s.get("saturation_ratio") or 0.0, p.get("saturation_ratio") or 0.0
        pr1, pr0 = s.get("clearing_price_usd") or 0.0, p.get("clearing_price_usd") or 0.0
        base = s.get("base_price_usd") or 0.0
        growth = (sup1 - sup0) / sup0 if sup0 > 0 else (1.0 if sup1 > 0 else 0.0)
        if sup1 <= 0:
            verdict = "UNSUPPLIED: nobody sells this yet; full base price available"
        elif growth > 0.25 and sat1 > sat0:
            verdict = "CROWDING: rivals are scaling supply fast; price falling"
        elif sat1 > 1.2:
            verdict = "SATURATED: price well below base"
        elif growth < -0.1:
            verdict = "THINNING: supply leaving; price recovering"
        else:
            verdict = "STABLE"
        out["sectors"][sid] = {"price": round(pr1, 2), "price_then": round(pr0, 2), "base": base,
                               "price_vs_base": round(pr1 / base, 3) if base else None,
                               "saturation": round(sat1, 3), "saturation_then": round(sat0, 3),
                               "supply": round(sup1, 2), "supply_growth": round(growth, 3), "verdict": verdict}
    return out


def _owned(state) -> dict:
    labels, blueprints = [], []
    try:
        for a in (state.asset_latest() or {}).values():
            if (a.get("health") or 0) > 0.05:
                labels.append(str(a.get("label", "")).lower())
    except Exception:
        pass
    try:
        snap = state.cached_snapshot() if hasattr(state, "cached_snapshot") else None
        for bp in ((snap or {}).get("blueprints") or []):
            blueprints.append(json.dumps(bp).lower())
    except Exception:
        pass
    text = " ".join(labels + blueprints)
    return {"shipyard": "zgfab" in text or "shipyard_core" in text, "return_capsule": "zgreturn" in text or "reentry" in text,
            "power_sat": "sunsat" in text or "g1" in text, "processor": "processor" in text, "compute": "compute" in text}


PLAYBOOKS = {
    "BEAMED_EXPANSION": "Launch more SunSat power satellites to LEO/MEO and keep them cool and healthy.",
    "ZERO_G_MANUFACTURING": "Run shipyard_core recipes (zero_g_biopharma / zblan_optical_fiber) at the fabricator: "
                            "lift inputs (refined_rare, silicon, water_ice), run one small batch to measure throughput, "
                            "return product with the re-entry capsule and sell via spot_trade (negative delta_tonnes); "
                            "scale only after the first sale.",
    "COMPUTE": "Deploy orbital compute modules where compute saturation is low.",
    "RARE_METALS": "Prospect, mine and refine rare metals for sale (long payback; needs landers/processors).",
    "HARVEST_AND_REPAIR": "No capex into crowded markets: maximise uptime of what we own (cooling, repairs, autonomy), "
                          "hold cash, scrap only wrecks.",
    "MILESTONE_SPRINT": "Finish milestones already in flight (safe return, booster recovery, escape) before new ventures.",
    "ENDGAME_CASH": "Stop all capex; keep assets healthy for appraisal; convert surplus inventory to cash.",
}


def score_playbooks(store, state=None, tick: Optional[int] = None) -> List[dict]:
    m = market_shifts(store)
    sec = (m or {}).get("sectors") or {}
    tick = tick if tick is not None else (m or {}).get("tick") or 0
    left = max(0, MATCH_END - tick)
    own = _owned(state) if state is not None else {}

    def s(sid):
        return sec.get(sid) or {}
    out = []

    def add(name, score, why):
        out.append({"playbook": name, "score": round(score, 2), "why": why, "what": PLAYBOOKS[name]})
    be, zg, cp, rm = s("beamed_energy"), s("zero_g_manufacturing"), s("orbital_compute"), s("rare_metals")
    if be:
        sc = (be.get("price_vs_base") or 0) * max(0.0, 1.5 - (be.get("saturation") or 0)) * min(1.0, left / 3000)
        if be.get("verdict", "").startswith("CROWDING"):
            sc *= 0.5
        add("BEAMED_EXPANSION", sc * 10, f"beamed {be.get('verdict')}; price ${be.get('price')} (was ${be.get('price_then')}), "
            f"saturation {be.get('saturation')} (was {be.get('saturation_then')}), supply {be.get('supply_growth', 0):+.0%}")
    if zg:
        cap = (1.0 if own.get("shipyard") else 0.4) * (1.0 if own.get("return_capsule") else 0.6)
        sc = (zg.get("price_vs_base") or 0) * max(0.0, 1.2 - (zg.get("saturation") or 0)) * cap * min(1.0, left / 1500)
        add("ZERO_G_MANUFACTURING", sc * 10 * 0.8, f"zero-g {zg.get('verdict')}; ${zg.get('price'):,.0f}/t; we own "
            f"shipyard={own.get('shipyard')}, return capsule={own.get('return_capsule')} (unproven throughput: test first)")
    if cp:
        sc = (cp.get("price_vs_base") or 0) * max(0.0, 1.2 - (cp.get("saturation") or 0)) * min(1.0, left / 3000)
        add("COMPUTE", sc * 10, f"compute {cp.get('verdict')}; saturation {cp.get('saturation')}")
    if rm:
        sc = (rm.get("price_vs_base") or 0) * max(0.0, 1.2 - (rm.get("saturation") or 0)) * \
            (0.6 if own.get("processor") else 0.2) * min(1.0, max(0.0, left - 2500) / 3000)
        add("RARE_METALS", sc * 10, f"rare metals {rm.get('verdict')}; needs mining hardware we "
            f"{'have' if own.get('processor') else 'do not have'}; long payback")
    crowded = sum(1 for v in sec.values() if (v.get("saturation") or 0) > 1.0)
    add("HARVEST_AND_REPAIR", 3.0 + crowded * 1.0, f"{crowded} sector(s) saturated; protect existing revenue first")
    add("MILESTONE_SPRINT", 4.0 if left > 1500 else 1.0, "milestones are judged alongside NEV; finish those in flight")
    add("ENDGAME_CASH", 10.0 if left < 800 else (5.0 if left < 1500 else 0.5), f"{left} ticks left")
    return sorted(out, key=lambda x: -x["score"])


def get_active(store) -> dict:
    return store.get_meta(ACTIVE_KEY, {}) or {}


def set_active(store, name: str, rationale: str, tick: Optional[int], author: str) -> dict:
    names = [n.strip().upper() for n in str(name).split("+") if n.strip()]
    bad = [n for n in names if n not in PLAYBOOKS]
    if not names or bad:
        return {"error": f"unknown playbook(s) {bad or name}; choose from {sorted(PLAYBOOKS)} (combine with '+')"}
    rec = {"playbooks": names, "rationale": str(rationale)[:600], "tick": tick, "author": author, "at": time.time()}
    store.set_meta(ACTIVE_KEY, rec)
    hist = store.get_meta(ACTIVE_KEY + "_history", []) or []
    store.set_meta(ACTIVE_KEY + "_history", (hist + [rec])[-30:])
    return {"ok": True, "active": names}


def check_shift(store, state, tick: int) -> Optional[str]:
    """Called by the runner every few ticks. Returns the new top playbook when it changed (a wake trigger)."""
    ranked = score_playbooks(store, state, tick)
    if not ranked:
        return None
    top = ranked[0]["playbook"]
    prev = (store.get_meta(RECOMMENDED_KEY, {}) or {}).get("playbook")
    store.set_meta(RECOMMENDED_KEY, {"playbook": top, "tick": tick, "ranked": ranked[:4]})
    return top if top != prev else None


def playbook_text(store) -> str:
    act = get_active(store)
    rec = store.get_meta(RECOMMENDED_KEY, {}) or {}
    parts = []
    if act.get("playbooks"):
        parts.append("ACTIVE PLAYBOOK (t%s, %s): %s -- %s" % (act.get("tick"), act.get("author"), " + ".join(act["playbooks"]),
                     " | ".join(PLAYBOOKS[n] for n in act["playbooks"])))
    if rec.get("ranked"):
        top = rec["ranked"][0]
        if not act.get("playbooks") or top["playbook"] not in act["playbooks"]:
            parts.append(f"MARKET SIGNAL: code now ranks {top['playbook']} first ({top['why']}). Strategy Review/CEO: "
                         "adopt it with set_active_playbook or say why not.")
    return "\n".join(parts)[:1400]


def playbook_tools(ctx) -> list:
    from .tools import ToolSpec, _schema, _wrap

    def tick():
        try:
            return ctx.state.tick()
        except Exception:
            return None

    def ranked(_a):
        return {"market_shifts": market_shifts(ctx.store), "ranked_playbooks": score_playbooks(ctx.store, ctx.state, tick()),
                "active": get_active(ctx.store)}

    def setp(a):
        return set_active(ctx.store, a.get("playbook", ""), a.get("rationale", ""), tick(), a.get("author", "agent"))
    return [
        ToolSpec("market_playbooks", "Market-shift detection (per sector price, saturation and supply growth vs ~150 "
                 "ticks ago: CROWDING / SATURATED / UNSUPPLIED / THINNING) and our playbooks ranked by fit, with the "
                 "currently active playbook.", _schema(), _wrap(ranked)),
        ToolSpec("set_active_playbook", "Adopt the company playbook (combine with '+', e.g. 'HARVEST_AND_REPAIR+"
                 "ZERO_G_MANUFACTURING'). It heads every department's digest until changed. Options: "
                 + ", ".join(sorted(PLAYBOOKS)),
                 _schema({"playbook": {"type": "string"}, "rationale": {"type": "string"},
                          "author": {"type": "string"}}, ["playbook", "rationale"]), _wrap(setp)),
    ]
