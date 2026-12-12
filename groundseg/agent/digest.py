"""Plain-text situation digest handed to the planner at the start of each cycle (< 12,000 chars)."""
from __future__ import annotations

import logging
from typing import Any, Optional

from .state import GameState

log = logging.getLogger("groundseg.agent.digest")

MATCH_END_TICK = 10080
MAX_DIGEST_CHARS = 12_000
DEFAULT_LOOKBACK_TICKS = 20
ALERT_SEVERITIES = ("alert", "warning", "critical", "error")
REPAIR_JUMP = 0.005  # health rise larger than this is treated as a repair, wear is measured after it


def _num(x: Any) -> Optional[float]:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _usd(x: Any) -> str:
    v = _num(x)
    return "unknown" if v is None else f"${v:,.0f}"


def asset_metrics(series: list[dict]) -> dict:
    """Health/thermal summary of one assembly from its telemetry series (oldest first).

    Wear is measured over the samples since the last repair (last health increase), as
    (first health - last health) / tick span.  ``ticks_to_5pct`` is None when not wearing.
    """
    out = {"health": None, "bus_temp_k": None, "node_id": None, "wear_per_tick": None, "ticks_to_5pct": None,
           "samples": len(series)}
    if not series:
        return out
    last = series[-1]
    out["health"] = _num(last.get("health"))
    out["bus_temp_k"] = _num(last.get("bus_temp_k"))
    out["node_id"] = last.get("node_id")
    pts = [(i if s.get("tick") is None else float(s["tick"]), _num(s.get("health"))) for i, s in enumerate(series)]
    pts = [(t, h) for t, h in pts if h is not None]
    start = 0
    for i in range(1, len(pts)):
        if pts[i][1] - pts[i - 1][1] > REPAIR_JUMP:
            start = i
    seg = pts[start:]
    if len(seg) < 2 or seg[-1][0] <= seg[0][0]:
        out["wear_per_tick"] = 0.0 if len(seg) >= 2 else None
        return out
    wear = (seg[0][1] - seg[-1][1]) / (seg[-1][0] - seg[0][0])
    out["wear_per_tick"] = round(max(0.0, wear), 6)
    if wear > 1e-9 and out["health"] is not None:
        out["ticks_to_5pct"] = round(max(0.0, (out["health"] - 0.05) / wear), 1)
    return out


def _sectors(macro: Optional[dict]) -> dict:
    if not isinstance(macro, dict):
        return {}
    s = macro.get("sectors") or (macro.get("macro_economy") or {}).get("sectors") or {}
    return s if isinstance(s, dict) else {}


def _our_score(snap: Optional[dict], leaderboard: Optional[dict]) -> tuple[dict, Optional[int], Optional[int], Any]:
    """(score dict, rank, field size, as-of tick).  Our leaderboard row overrides the NEV figures of
    the compact snapshot when it is newer; otherwise it only fills gaps."""
    score = dict((snap or {}).get("score") or {})
    as_of = (snap or {}).get("tick")
    cid = (snap or {}).get("company_id") or score.get("company_id")
    rank = total = None
    rows = (leaderboard or {}).get("leaderboard") or []
    if isinstance(rows, list):
        total = len(rows) or None
        lb_tick = (leaderboard or {}).get("tick")
        newer = lb_tick is not None and (as_of is None or lb_tick > as_of)
        for row in rows:
            sc = (row or {}).get("score") or {}
            if cid and sc.get("company_id") == cid:
                rank = row.get("rank")
                for k, v in sc.items():
                    score.setdefault(k, v)
                if newer:
                    for k in ("net_economic_value", "physical_off_earth_assets_value"):
                        if sc.get(k) is not None:
                            score[k] = sc[k]
                    as_of = lb_tick
                break
    return score, rank, total, as_of


def _decision_line(d: dict) -> str:
    acts = d.get("actions") or []
    kinds = [a.get("kind", "?") for a in acts if isinstance(a, dict)] if isinstance(acts, list) else []
    uniq: dict[str, int] = {}
    for k in kinds:
        uniq[k] = uniq.get(k, 0) + 1
    kind_s = ", ".join(f"{k}x{n}" if n > 1 else k for k, n in uniq.items()) or "-"
    v = d.get("verdict") or {}
    if isinstance(v, dict):
        ok = v.get("approved")
        verdict = "approved" if ok else ("rejected" if ok is not None else "?")
        reasons = v.get("reasons") or v.get("reason")
        if not ok and reasons:
            r = reasons[0] if isinstance(reasons, list) else reasons
            verdict += f" ({str(r)[:100]})"
    else:
        verdict = str(v)[:60]
    return f"- t{d.get('tick')} [{d.get('cycle_id', '')}] {kind_s} | gate {verdict} | status {d.get('status')}"


def build_digest(state: GameState, memory) -> str:
    lines: list[str] = []
    pulse = state.pulse() or {}
    tick = state.tick()
    try:
        snap = state.snapshot()
    except Exception as e:  # never let the digest fail
        log.warning("digest snapshot failed: %s", e)
        snap = state.cached_snapshot() if hasattr(state, "cached_snapshot") else None
    leaderboard = _safe(lambda: state.market("leaderboard"))
    score, rank, total, nev_tick = _our_score(snap, leaderboard)

    left = MATCH_END_TICK - tick if tick is not None else None
    lines.append(f"== Situation digest @ tick {tick if tick is not None else 'unknown'} "
                 f"({left if left is not None else '?'} ticks left of {MATCH_END_TICK}) ==")
    cash = state.cash()
    lines.append(f"Cash: {_usd(cash)}{'  (NO PULSE YET: cash unknown, spending is blocked)' if cash is None else ''}"
                 f" | credit debt {_usd(pulse.get('credit_debt', score.get('credit_debt')))}"
                 f" | escrow {_usd(score.get('escrowed_cash'))}")
    lines.append(f"NEV: {_usd(score.get('net_economic_value'))}"
                 f"{f' (as of tick {nev_tick})' if nev_tick is not None else ''}"
                 f" | off-Earth value {_usd(score.get('physical_off_earth_assets_value'))}"
                 f" | rank {rank if rank is not None else '?'}{f' of {total}' if total else ''}")
    lines.append(f"Revenue to date: beamed power {_usd(pulse.get('beamed_power_revenue_usd'))}"
                 f" | orbital compute {_usd(pulse.get('orbital_compute_revenue_usd'))}")
    w = pulse.get("home_weather") or {}
    if pulse:
        lines.append(f"Home {pulse.get('home_spaceport_id', '?')}: clearance {w.get('clearance')}, "
                     f"wind shear {w.get('wind_shear_ms')}, in transit {pulse.get('in_transit_count')}, "
                     f"command queue {pulse.get('command_queue_len')}")

    # ---- assets
    assets = _safe(state.asset_latest) or {}
    newest = max((a.get("tick") or 0 for a in assets.values()), default=0)
    lines.append("")
    live = {k: a for k, a in assets.items() if (a.get("tick") or 0) >= newest - DEFAULT_LOOKBACK_TICKS}
    gone = {k: a for k, a in assets.items() if k not in live}
    lines.append(f"Assemblies reporting ({len(live)}):")
    for i, (aid, a) in enumerate(sorted(live.items())):
        if i >= 25:
            lines.append(f"- ... {len(live) - 25} more (use get_state / get_asset_history)")
            break
        m = asset_metrics(_safe(lambda: state.asset_series(aid, 200)) or [a])
        wear = m["wear_per_tick"]
        if m["health"] is not None and m["health"] <= 0.05:
            life = "WRECK (<=5% health)"
        elif m["ticks_to_5pct"] is not None:
            life = f"5% in {m['ticks_to_5pct']:.0f} ticks"
        else:
            life = "not wearing"
        flags = []
        if a.get("has_fault"):
            flags.append("FAULT")
        if a.get("in_transit"):
            flags.append("in transit")
        lines.append(f"- {aid} '{a.get('label', '')}' @ {m['node_id']} health {m['health']} "
                     f"bus {m['bus_temp_k']} K power {a.get('power_ratio')} battery {a.get('battery_kwh')} kWh | "
                     f"wear {wear if wear is not None else '?'}/tick, {life}"
                     f"{' [' + ', '.join(flags) + ']' if flags else ''}")
    if gone:
        parts = [f"{aid} '{a.get('label', '')}' t{a.get('tick')} h{a.get('health')}" for aid, a in sorted(gone.items())]
        lines.append(f"No telemetry for >{DEFAULT_LOOKBACK_TICKS} ticks (lost/destroyed?): " + "; ".join(parts)[:900])

    # ---- market
    lines.append("")
    sectors = _sectors(_safe(lambda: state.market("macro")))
    lines.append("Market sectors:" if sectors else "Market sectors: no macro snapshot yet")
    for sid, s in sorted(sectors.items()):
        if not isinstance(s, dict):
            continue
        cp, bp, sat = _num(s.get("clearing_price_usd")), _num(s.get("base_price_usd")), _num(s.get("saturation_ratio"))
        lines.append(f"- {sid}: clearing ${cp if cp is not None else 0:,.2f}/{s.get('unit_label', 'unit')} "
                     f"(base ${bp if bp is not None else 0:,.2f}), saturation "
                     f"{f'{sat:.2f}' if sat is not None else '?'}")
    rfps = _safe(lambda: state.market("rfps")) or {}
    rfp_list = rfps.get("rfps") if isinstance(rfps, dict) else None
    if isinstance(rfp_list, list):
        def is_open(r: Any) -> bool:
            if not isinstance(r, dict):
                return True
            if str(r.get("status") or "open").lower() != "open":
                return False
            dl = _num(r.get("bid_deadline_tick"))
            return tick is None or dl is None or dl >= tick
        open_n = sum(1 for r in rfp_list if is_open(r))
        lines.append(f"Open RFPs (accepting bids): {open_n} of {len(rfp_list)} listed "
                     f"(consortiums {len(rfps.get('consortiums') or [])}, "
                     f"public utilities {len(rfps.get('public_utilities') or [])})")
    else:
        lines.append("Open RFPs: unknown (no snapshot)")

    # ---- since last cycle
    reports = _safe(lambda: memory.cycle_reports(1)) or []
    last_tick = reports[0].get("tick") if reports and isinstance(reports[0], dict) else None
    if last_tick is None:
        since = max(0, (tick or 0) - DEFAULT_LOOKBACK_TICKS)
        lines.append("")
        lines.append(f"Since tick {since} (no previous cycle report):")
    else:
        since = int(last_tick)
        lines.append("")
        lines.append(f"Since last cycle report (tick {since}):")
        prev = str(reports[0].get("report") or "").strip().replace("\n", " ")
        if prev:
            lines.append(f"  Previous report: {prev[:600]}")
    receipts = _safe(lambda: state.receipts(since, 15)) or []
    lines.append(f"  Receipts ({len(receipts)} shown):" if receipts else "  Receipts: none")
    for r in receipts:
        lines.append(f"  - t{r.get('tick')} {'OK' if r.get('ok') else 'FAIL'}: {str(r.get('summary'))[:200]}")
    events = _safe(lambda: state.events(since, None, 200)) or []
    alerts: dict[tuple, list] = {}
    for e in events:
        if str(e.get("severity") or "").lower() in ALERT_SEVERITIES:
            key = (e.get("severity"), e.get("category"), e.get("message"))
            alerts.setdefault(key, []).append(e.get("tick"))
    lines.append(f"  Alert/warning events ({len(alerts)} distinct):" if alerts else "  Alert/warning events: none")
    for (sev, cat, msg), ticks in list(alerts.items())[-15:]:
        rep = f" x{len(ticks)} (last t{ticks[-1]})" if len(ticks) > 1 else f" t{ticks[0]}"
        lines.append(f"  - [{sev}/{cat}]{rep}: {str(msg)[:240]}")

    # ---- decisions and lessons (kept intact when the digest has to be trimmed)
    head, lines = lines, []
    decisions = _safe(lambda: memory.recent_decisions(10)) or []
    lines.append("")
    lines.append(f"Last {len(decisions)} decisions (newest first):" if decisions else "Decisions: none yet")
    for d in decisions:
        if isinstance(d, dict):
            lines.append(_decision_line(d))
    lessons = _safe(memory.lessons) or []
    lines.append("")
    lines.append("Active lessons:" if lessons else "Active lessons: none")
    for les in lessons:
        lid = getattr(les, "id", None)
        text = getattr(les, "text", les)
        ev = getattr(les, "evidence", "")
        lines.append(f"- [L{lid}] {text}{f' (evidence: {ev})' if ev else ''}")

    marker = "\n...[truncated; use the read tools for detail]"
    budget = MAX_DIGEST_CHARS - 1
    tail = "\n".join(lines)
    if len(tail) > budget // 2:
        tail = tail[:budget // 2 - len(marker)] + marker
    head_text = "\n".join(head)
    room = budget - len(tail) - 1
    if len(head_text) > room:
        head_text = head_text[:room - len(marker)] + marker
    return head_text + "\n" + tail


def _safe(fn):
    try:
        return fn()
    except Exception as e:
        log.warning("digest section failed: %s", e)
        return None
