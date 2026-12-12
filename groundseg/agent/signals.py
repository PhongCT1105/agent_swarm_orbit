"""Cheap, deterministic change detectors over the ground-segment store.

``SignalDetector.scan()`` runs every detector against the SQLite data the ingestor keeps
writing (never the network), drops anything already raised for the same (kind, subject)
within ``cooldown_ticks``, persists the rest in ``agent_signals`` and returns them.  Each
detector is robust to missing data: no rows means no signals, never an exception.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..db import Store
from .digest import asset_metrics
from .state import GameState
from .tools import ToolSpec, fit_json

log = logging.getLogger("groundseg.agent.signals")

SEVERITIES = ("info", "warning", "alert")
_RANK = {s: i for i, s in enumerate(SEVERITIES)}

SECONDS_PER_TICK = 2.5          # wall-clock fallback for the cooldown when the tick is unknown
LOOKBACK_TICKS = 20             # market / leaderboard comparison distance
LIVE_TICKS = 20                 # an assembly reporting within this many ticks is "live"
SILENT_MAX_TICKS = 200
PULSE_WINDOW_TICKS = 10
PRICE_SHIFT_PCT = 0.10
RIVAL_NEV_PCT = 0.15
RIVAL_OFF_EARTH_JUMP_USD = 500_000.0
OUR_NEV_DROP_PCT = 0.10
WEAR_ALERT_TICKS = 10
WEAR_WARN_TICKS = 25
HOT_WARN_K = 330.0
HOT_ALERT_K = 360.0
WRECK_HEALTH = 0.05
STALL_MIN_HEALTH = 0.3
EXTERNAL_SPEND_SLACK_USD = 50_000.0
SPEND_TS_SLACK_S = 10.0         # agent spend is recorded just before the cash drop shows in a pulse

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick INTEGER,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    subject TEXT NOT NULL,
    message TEXT NOT NULL,
    data TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_signals_kind_subject ON agent_signals(kind, subject, tick);
"""


@dataclass
class Signal:
    kind: str
    severity: str  # "info" | "warning" | "alert"
    subject: str
    message: str
    tick: int | None
    data: dict = field(default_factory=dict)


def _num(x: Any) -> Optional[float]:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _usd(x: Optional[float]) -> str:
    return "?" if x is None else f"${x:,.0f}"


def _pct(old: Optional[float], new: Optional[float]) -> Optional[float]:
    if old is None or new is None or abs(old) < 1e-9:
        return None
    return (new - old) / abs(old)


def _sectors(macro: Any) -> dict:
    if not isinstance(macro, dict):
        return {}
    s = macro.get("sectors") or (macro.get("macro_economy") or {}).get("sectors") or {}
    return s if isinstance(s, dict) else {}


def _is_earth(node: Any) -> bool:
    return str(node or "").startswith("earth")


class SignalDetector:
    def __init__(self, state: GameState, store: Store, cooldown_ticks: int = 20):
        self.state = state
        self.store = store
        self.conn = store.conn
        self.cooldown_ticks = int(cooldown_ticks)
        self.conn.executescript(SCHEMA)
        self.detectors: list[Callable[[Optional[int]], list[Signal]]] = [
            self._market_shift, self._saturation_cross, self._rival_move, self._asset_wear, self._asset_hot,
            self._asset_silent, self._revenue_stall, self._external_spend, self._weather, self._rfp_open]

    # ================================================================ public
    def scan(self, tick: int | None = None) -> list[Signal]:
        now = tick if tick is not None else self._now_tick()
        found: list[Signal] = []
        for det in self.detectors:
            try:
                found.extend(det(now) or [])
            except Exception as e:  # one broken detector must not hide the others
                log.warning("signal detector %s failed: %s", getattr(det, "__name__", det), e)
        out: list[Signal] = []
        seen: set[tuple[str, str]] = set()
        for s in found:
            key = (s.kind, s.subject)
            if key in seen or self._in_cooldown(s.kind, s.subject, now):
                continue
            seen.add(key)
            s.tick = now
            self._persist(s)
            out.append(s)
        return out

    def recent(self, limit: int = 30, min_severity: str = "info") -> list[dict]:
        if min_severity not in _RANK:
            raise ValueError(f"min_severity must be one of {', '.join(SEVERITIES)}")
        allowed = [s for s in SEVERITIES if _RANK[s] >= _RANK[min_severity]]
        rows = self.conn.execute(
            f"SELECT id, tick, kind, severity, subject, message, data, created_at FROM agent_signals "
            f"WHERE severity IN ({','.join('?' * len(allowed))}) ORDER BY id DESC LIMIT ?",
            (*allowed, max(1, int(limit)))).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["data"] = json.loads(d["data"])
            except (TypeError, ValueError):
                d["data"] = {}
            out.append(d)
        return out

    # ============================================================== plumbing
    def _now_tick(self) -> Optional[int]:
        try:
            t = self.state.tick()
        except Exception:
            t = None
        if t is not None:
            return int(t)
        for q in ("SELECT MAX(tick) FROM packets WHERE kind='telemetry_pulse'",
                  "SELECT MAX(tick) FROM assembly_telemetry"):
            r = self.conn.execute(q).fetchone()
            if r and r[0] is not None:
                return int(r[0])
        return None

    def _in_cooldown(self, kind: str, subject: str, now: Optional[int]) -> bool:
        if self.cooldown_ticks <= 0:
            return False
        if now is None:
            since = time.time() - self.cooldown_ticks * SECONDS_PER_TICK
            r = self.conn.execute("SELECT 1 FROM agent_signals WHERE kind=? AND subject=? AND created_at > ? LIMIT 1",
                                  (kind, subject, since)).fetchone()
        else:
            r = self.conn.execute("SELECT 1 FROM agent_signals WHERE kind=? AND subject=? AND tick IS NOT NULL "
                                  "AND tick > ? LIMIT 1", (kind, subject, now - self.cooldown_ticks)).fetchone()
        return r is not None

    def _persist(self, s: Signal) -> None:
        self.conn.execute("INSERT INTO agent_signals(tick, kind, severity, subject, message, data, created_at) "
                          "VALUES(?,?,?,?,?,?,?)",
                          (s.tick, s.kind, s.severity, s.subject, s.message,
                           json.dumps(s.data, default=str, separators=(",", ":")), time.time()))

    def _snapshot_at(self, source: str, max_tick: Optional[int] = None, strict: bool = False) -> Optional[dict]:
        """Newest market snapshot (by tick) of ``source``, optionally at/before ``max_tick``."""
        q = "SELECT tick, data FROM market_snapshots WHERE source=? AND tick IS NOT NULL"
        args: list[Any] = [source]
        if max_tick is not None:
            q += " AND tick < ?" if strict else " AND tick <= ?"
            args.append(int(max_tick))
        r = self.conn.execute(q + " ORDER BY tick DESC, id DESC LIMIT 1", args).fetchone()
        if not r:
            return None
        try:
            data = json.loads(r["data"])
        except (TypeError, ValueError):
            return None
        return {"tick": int(r["tick"]), "data": data}

    def _pulses(self, since_tick: int) -> list[dict]:
        rows = self.conn.execute("SELECT tick, data, received_at FROM packets WHERE kind='telemetry_pulse' AND tick >= ? "
                                 "ORDER BY tick, seq", (int(since_tick),)).fetchall()
        out = []
        for r in rows:
            try:
                d = json.loads(r["data"])
            except (TypeError, ValueError):
                continue
            if isinstance(d, dict):
                d["_tick"] = int(r["tick"])
                d["_received_at"] = r["received_at"]
                out.append(d)
        return out

    def _latest_pulse_tick(self) -> Optional[int]:
        r = self.conn.execute("SELECT MAX(tick) FROM packets WHERE kind='telemetry_pulse'").fetchone()
        return int(r[0]) if r and r[0] is not None else None

    def _pulse_window(self) -> Optional[tuple[dict, dict]]:
        """(reference pulse ~PULSE_WINDOW_TICKS before the latest, latest pulse) or None."""
        latest_t = self._latest_pulse_tick()
        if latest_t is None:
            return None
        pulses = self._pulses(latest_t - 2 * PULSE_WINDOW_TICKS)
        if len(pulses) < 2:
            return None
        latest = pulses[-1]
        refs = [p for p in pulses if p["_tick"] <= latest_t - PULSE_WINDOW_TICKS]
        if not refs:
            return None
        return refs[-1], latest

    def _assets(self, now: Optional[int]) -> tuple[dict[str, dict], Optional[int]]:
        assets = self.state.asset_latest() or {}
        newest = max((int(a.get("tick") or 0) for a in assets.values()), default=None)
        ref = now if now is not None else newest
        if ref is not None and newest is not None:
            ref = max(ref, newest)
        return assets, ref

    def _live_assets(self, now: Optional[int]) -> list[tuple[str, dict]]:
        assets, ref = self._assets(now)
        if ref is None:
            return []
        return [(aid, a) for aid, a in sorted(assets.items()) if int(a.get("tick") or 0) >= ref - LIVE_TICKS]

    # ============================================================== detectors
    def _market_shift(self, now: Optional[int]) -> list[Signal]:
        latest = self._snapshot_at("macro")
        if not latest:
            return []
        ref = self._snapshot_at("macro", latest["tick"] - LOOKBACK_TICKS)
        if not ref:
            return []
        old_s, new_s = _sectors(ref["data"]), _sectors(latest["data"])
        out = []
        for sid, s in sorted(new_s.items()):
            o = old_s.get(sid)
            if not isinstance(s, dict) or not isinstance(o, dict):
                continue
            old_p, new_p = _num(o.get("clearing_price_usd")), _num(s.get("clearing_price_usd"))
            pct = _pct(old_p, new_p)
            if pct is None or abs(pct) <= PRICE_SHIFT_PCT:
                continue
            out.append(Signal("market_shift", "warning", sid,
                              f"{sid} clearing price {'up' if pct > 0 else 'down'} {abs(pct):.0%} "
                              f"(${old_p:,.2f} at t{ref['tick']} -> ${new_p:,.2f} at t{latest['tick']})",
                              now, {"sector": sid, "old_price": old_p, "new_price": new_p, "change_pct": round(pct, 4),
                                    "from_tick": ref["tick"], "to_tick": latest["tick"]}))
        return out

    def _saturation_cross(self, now: Optional[int]) -> list[Signal]:
        latest = self._snapshot_at("macro")
        if not latest:
            return []
        prev = self._snapshot_at("macro", latest["tick"], strict=True)
        if not prev:
            return []
        old_s, new_s = _sectors(prev["data"]), _sectors(latest["data"])
        out = []
        for sid, s in sorted(new_s.items()):
            o = old_s.get(sid)
            if not isinstance(s, dict) or not isinstance(o, dict):
                continue
            a, b = _num(o.get("saturation_ratio")), _num(s.get("saturation_ratio"))
            if a is None or b is None or (a >= 1.0) == (b >= 1.0):
                continue
            direction = "oversupplied (>= 1.0)" if b >= 1.0 else "back under 1.0"
            out.append(Signal("saturation_cross", "warning", sid,
                              f"{sid} saturation {a:.2f} -> {b:.2f}: now {direction}",
                              now, {"sector": sid, "old_saturation": a, "new_saturation": b,
                                    "from_tick": prev["tick"], "to_tick": latest["tick"]}))
        return out

    def _rival_move(self, now: Optional[int]) -> list[Signal]:
        latest = self._snapshot_at("leaderboard")
        if not latest:
            return []
        ref = self._snapshot_at("leaderboard", latest["tick"] - LOOKBACK_TICKS)
        if not ref:
            return []
        hello = self.store.get_meta("hello") or {}
        us = hello.get("company_id") if isinstance(hello, dict) else None

        def rows(snap: dict) -> dict[str, tuple[int, dict]]:
            lb = snap["data"].get("leaderboard") if isinstance(snap["data"], dict) else None
            out: dict[str, tuple[int, dict]] = {}
            for i, row in enumerate(lb if isinstance(lb, list) else []):
                sc = (row or {}).get("score") if isinstance(row, dict) else None
                if isinstance(sc, dict) and sc.get("company_id"):
                    rank = row.get("rank")
                    out[str(sc["company_id"])] = (int(rank) if isinstance(rank, (int, float)) else i + 1, sc)
            return out

        old_rows, new_rows = rows(ref), rows(latest)
        span = f"t{ref['tick']} -> t{latest['tick']}"
        out = []
        for cid, (rank, sc) in new_rows.items():
            if cid not in old_rows:
                continue
            old = old_rows[cid][1]
            o_nev, n_nev = _num(old.get("net_economic_value")), _num(sc.get("net_economic_value"))
            o_off, n_off = _num(old.get("physical_off_earth_assets_value")), _num(sc.get("physical_off_earth_assets_value"))
            nev_pct = _pct(o_nev, n_nev)
            data = {"company_id": cid, "name": sc.get("name"), "rank": rank, "old_nev": o_nev, "new_nev": n_nev,
                    "nev_change_pct": None if nev_pct is None else round(nev_pct, 4), "old_off_earth": o_off,
                    "new_off_earth": n_off, "from_tick": ref["tick"], "to_tick": latest["tick"]}
            if us and cid == us:
                if nev_pct is not None and nev_pct < -OUR_NEV_DROP_PCT:
                    data["is_us"] = True
                    out.append(Signal("rival_move", "alert", cid,
                                      f"OUR net economic value fell {abs(nev_pct):.0%} ({_usd(o_nev)} -> {_usd(n_nev)}, "
                                      f"{span}); rank {rank}", now, data))
                continue
            reasons = []
            if nev_pct is not None and abs(nev_pct) > RIVAL_NEV_PCT:
                reasons.append(f"NEV {'+' if nev_pct > 0 else '-'}{abs(nev_pct):.0%} ({_usd(o_nev)} -> {_usd(n_nev)})")
            if o_off is not None and n_off is not None and n_off - o_off > RIVAL_OFF_EARTH_JUMP_USD:
                reasons.append(f"off-Earth assets +{_usd(n_off - o_off)} (now {_usd(n_off)})")
            if not reasons:
                continue
            sev = "alert" if rank <= 3 else "info"
            out.append(Signal("rival_move", sev, cid,
                              f"Rival {sc.get('name') or cid} (rank {rank}): {'; '.join(reasons)} [{span}]", now, data))
        return out

    def _asset_wear(self, now: Optional[int]) -> list[Signal]:
        out = []
        for aid, a in self._live_assets(now):
            m = asset_metrics(self.state.asset_series(aid, 200))
            ttl, health = m.get("ticks_to_5pct"), m.get("health")
            if ttl is None or health is None or health <= WRECK_HEALTH:
                continue
            if ttl < WEAR_ALERT_TICKS:
                sev = "alert"
            elif ttl < WEAR_WARN_TICKS:
                sev = "warning"
            else:
                continue
            out.append(Signal("asset_wear", sev, aid,
                              f"{aid} '{a.get('label', '')}' @ {m.get('node_id')} health {health:.2f}, wearing "
                              f"{m.get('wear_per_tick')}/tick: reaches 5% in ~{ttl:.0f} ticks",
                              now, {"assembly_id": aid, "label": a.get("label"), **m}))
        return out

    def _asset_hot(self, now: Optional[int]) -> list[Signal]:
        out = []
        for aid, a in self._live_assets(now):
            temps = [_num(s.get("bus_temp_k")) for s in self.state.asset_series(aid, 3)]
            temps = [t for t in temps if t is not None]
            if not temps:
                continue
            last = temps[-1]
            rising = len(temps) >= 3 and temps[-3] < temps[-2] < temps[-1]
            if last > HOT_ALERT_K:
                sev = "alert"
            elif last > HOT_WARN_K and rising:
                sev = "warning"
            else:
                continue
            out.append(Signal("asset_hot", sev, aid,
                              f"{aid} '{a.get('label', '')}' @ {a.get('node_id')} bus {last:.1f} K"
                              f"{' and rising' if rising else ''} (samples {', '.join(f'{t:.1f}' for t in temps)})",
                              now, {"assembly_id": aid, "label": a.get("label"), "bus_temp_k": last,
                                    "recent_temps": temps, "rising": rising}))
        return out

    def _asset_silent(self, now: Optional[int]) -> list[Signal]:
        assets, ref = self._assets(now)
        if ref is None:
            return []
        out = []
        for aid, a in sorted(assets.items()):
            age = ref - int(a.get("tick") or 0)
            health = _num(a.get("health"))
            if not (LIVE_TICKS <= age <= SILENT_MAX_TICKS) or health is None or health <= WRECK_HEALTH:
                continue
            out.append(Signal("asset_silent", "warning", aid,
                              f"lost contact with {aid} '{a.get('label', '')}' @ {a.get('node_id')}: no telemetry for "
                              f"{age} ticks (last t{a.get('tick')}, health {health:.2f})",
                              now, {"assembly_id": aid, "label": a.get("label"), "last_tick": a.get("tick"),
                                    "age_ticks": age, "last_health": health, "node_id": a.get("node_id")}))
        return out

    def _revenue_stall(self, now: Optional[int]) -> list[Signal]:
        win = self._pulse_window()
        if not win:
            return []
        ref, latest = win
        a, b = _num(ref.get("beamed_power_revenue_usd")), _num(latest.get("beamed_power_revenue_usd"))
        if a is None or b is None or abs(b - a) > 1e-6:
            return []
        producers = [aid for aid, x in self._live_assets(now)
                     if not _is_earth(x.get("node_id")) and (_num(x.get("health")) or 0.0) > STALL_MIN_HEALTH]
        if not producers:
            return []
        return [Signal("revenue_stall", "warning", "beamed_power",
                       f"beamed power revenue flat at {_usd(b)} since t{ref['_tick']} while {len(producers)} healthy "
                       f"off-Earth assemblies report", now,
                       {"revenue_usd": b, "from_tick": ref["_tick"], "to_tick": latest["_tick"],
                        "healthy_off_earth": producers[:20]})]

    def _external_spend(self, now: Optional[int]) -> list[Signal]:
        win = self._pulse_window()
        if not win:
            return []
        ref, latest = win
        c0, c1 = _num(ref.get("cash")), _num(latest.get("cash"))
        if c0 is None or c1 is None:
            return []
        drop = c0 - c1
        if drop <= EXTERNAL_SPEND_SLACK_USD:
            return []
        since_ts = (_num(ref.get("_received_at")) or time.time()) - SPEND_TS_SLACK_S
        spent = self._agent_spent_since(since_ts)
        if drop <= spent + EXTERNAL_SPEND_SLACK_USD:
            return []
        unexplained = drop - spent
        return [Signal("external_spend", "alert", "cash",
                       f"cash fell {_usd(drop)} from t{ref['_tick']} to t{latest['_tick']} but the agent only recorded "
                       f"{_usd(spent)}: {_usd(unexplained)} spend not made by the agent (someone else is acting on "
                       f"the account?)", now,
                       {"cash_from": c0, "cash_to": c1, "drop": drop, "agent_spend": spent,
                        "unexplained": unexplained, "from_tick": ref["_tick"], "to_tick": latest["_tick"]})]

    def _agent_spent_since(self, since_ts: float) -> float:
        try:
            r = self.conn.execute("SELECT COALESCE(SUM(amount), 0) FROM agent_spend WHERE ts >= ?",
                                  (since_ts,)).fetchone()
        except Exception:  # table missing: nothing recorded
            return 0.0
        return float(r[0] or 0.0)

    def _weather(self, now: Optional[int]) -> list[Signal]:
        latest_t = self._latest_pulse_tick()
        if latest_t is None:
            return []
        pulses = self._pulses(latest_t - PULSE_WINDOW_TICKS)
        states = []
        for p in pulses:
            w = p.get("home_weather")
            c = w.get("clearance") if isinstance(w, dict) else None
            if c is not None:
                states.append((p["_tick"], str(c)))
        # the most recent to/from-"clear" transition in the window (so it always matches the current state)
        for i in range(len(states) - 1, 0, -1):
            (t0, c0), (t1, c1) = states[i - 1], states[i]
            if (c0 == "clear") != (c1 == "clear"):
                opened = c1 == "clear"
                return [Signal("weather", "info", "home_weather",
                               f"home launch weather {'cleared' if opened else 'closed'}: {c0} -> {c1} at t{t1}",
                               now, {"from": c0, "to": c1, "tick": t1, "clear": opened})]
        return []

    def _rfp_open(self, now: Optional[int]) -> list[Signal]:
        snap = self._snapshot_at("rfps")
        if not snap or not isinstance(snap["data"], dict):
            return []
        rfps = snap["data"].get("rfps")
        if not isinstance(rfps, list):
            return []
        ref = now if now is not None else snap["tick"]
        out = []
        for r in rfps:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            dl = _num(r.get("bid_deadline_tick"))
            if dl is None or ref is None or dl <= ref:
                continue
            if str(r.get("status") or "open").lower() != "open":
                continue
            rid = str(r["id"])
            if self.conn.execute("SELECT 1 FROM agent_signals WHERE kind='rfp_open' AND subject=? LIMIT 1",
                                 (rid,)).fetchone():
                continue
            out.append(Signal("rfp_open", "info", rid,
                              f"RFP open: {r.get('title') or rid} ({r.get('kind')}, payout {_usd(_num(r.get('payout')))}, "
                              f"target {r.get('target_node')}) bids close t{int(dl)}",
                              now, {k: r.get(k) for k in ("id", "title", "kind", "payout", "target_node", "commodity",
                                                          "quantity", "min_kw", "bid_deadline_tick", "deadline_tick",
                                                          "auction_mode", "bid_count", "max_winners")}))
        return out


# ===================================================================== tool
def signal_tools(detector: SignalDetector) -> list[ToolSpec]:
    def get_signals(args: Any) -> Any:
        try:
            if args is None:
                args = {}
            if not isinstance(args, dict):
                return {"error": "tool input must be a JSON object"}
            sev = args.get("min_severity") or "info"
            if sev not in _RANK:
                return {"error": f"min_severity must be one of {', '.join(SEVERITIES)}"}
            try:
                limit = max(1, min(100, int(args.get("limit", 30))))
            except (TypeError, ValueError):
                return {"error": "limit must be an integer"}
            new = 0
            try:
                new = len(detector.scan())
            except Exception as e:  # stale signals are still useful
                log.warning("signal scan in get_signals failed: %s", e)
            sigs = detector.recent(limit=limit, min_severity=sev)
            return fit_json({"new_signals": new, "count": len(sigs), "signals": sigs})
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"[:2000]}

    return [ToolSpec(
        name="get_signals",
        description=("Recent automatic change signals, newest first (a fresh scan runs first): market price shifts, "
                     "sector saturation crossings, rival/our NEV moves, asset wear/overheat/lost contact, revenue "
                     "stalls, cash drops not made by the agent, launch-weather changes, newly opened RFPs. "
                     "Each has tick, kind, severity (info|warning|alert), subject, message, data."),
        input_schema={"type": "object", "additionalProperties": False, "properties": {
            "min_severity": {"type": "string", "enum": list(SEVERITIES),
                             "description": "Lowest severity to include (default info)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100,
                      "description": "Maximum signals to return (default 30)."}}},
        handler=get_signals)]
