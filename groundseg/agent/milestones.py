"""Milestone tracker: which of the event's milestones (orbit, escape, safe return, sustained industry...) we
have, which rivals have, and the concrete next steps to the next one.

Everything is derived from data already in the store -- no network, no writes:

* leaderboard snapshots (``market_snapshots`` 'leaderboard'): per-company public milestone fields
  (``earth_orbit_achieved``, ``booster_recovered_count``, ``physical_off_earth_assets_value``,
  ``vacuum_shipyard_deployed``, revenue and contract counters);
* the cached compact telemetry (``state_snapshots`` 'telemetry_compact'): our own ``score`` (same fields),
  assemblies, flight software, payload kits and the tournament submission status;
* receipts (``ORBIT ACHIEVED (flt-...)``, ``deployed kit ... at <node>``), logistics events
  (``asm-... arrived at <node> from ...``), flight playbacks (phase/outcome/booster_recovered) and
  per-assembly telemetry node ids;
* the cached catalog, to tell Earth-orbit nodes from cislunar / deep-space ones.

Milestones are monotonic: any source proving one is enough.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .tools import ToolSpec, _int, _schema, _wrap

TEXT_LIMIT = 800

# Fallback node classes when no catalog is cached (ids from the live v18 catalog).
EARTH_ORBIT_NODES = frozenset({"leo_return", "leo_freeflyer", "leo_equatorial", "sso_polar", "meo_ring", "geo_ring"})
HIGH_ORBIT_NODES = frozenset({"meo_ring", "geo_ring"})
HIGH_ORBIT_MIN_A_KM = 20_000.0
REVENUE_FIELDS = ("beamed_power_revenue_usd", "orbital_compute_revenue_usd", "utility_revenue")
COUNT_FIELDS = ("contracts_completed", "rfp_wins", "consortium_wins")

_ORBIT_RE = re.compile(r"ORBIT ACHIEVED \((flt-[\w-]+)\)")
_DEPLOY_RE = re.compile(r"deployed kit (\S+) as '([^']*)' \((\S+)\) at (\S+)")
_ARRIVE_RE = re.compile(r"(\S+) arrived at (\S+) from (\S+)")
_REACHED_RE = re.compile(r"reached (\w+) \(")
_RETURN_RE = re.compile(r"\b(splashdown|safely (?:landed|returned)|reentry (?:succeeded|success|complete))", re.I)


@dataclass(frozen=True)
class Milestone:
    key: str
    title: str
    public: bool            # visible for rivals on the leaderboard
    steps: Tuple[Tuple[str, str], ...]   # (department, step)


# Ordered ladder: the event names orbit, escape, safe return and sustained industry; the leaderboard
# additionally publishes booster recovery, off-Earth asset value and the vacuum shipyard flag.
LADDER: Tuple[Milestone, ...] = (
    Milestone("first_orbit", "Earth orbit", True, (
        ("launch", "plan_launch for the launcher + payload kits (checked batch: spot_trade fuel, refuel_assembly, "
                   "launch_transit with launch_azimuth_deg from solve_azimuth)"),
        ("engineering", "upload_flight_software phase=ascent, then bind_flight_software to the launcher"),
        ("exploration", "one run_flight_qualification ascent ($2k) with the bound program before the live launch"),
        ("launch", "launch_window: wait for clear weather, never weather_override"),
        ("launch", "submit; wait for the 'ORBIT ACHIEVED (flt-...)' receipt, then deploy_kit at the node"),
    )),
    Milestone("off_earth_infrastructure", "Off-Earth infrastructure deployed", True, (
        ("launch", "deploy_kit the payload kits at the parking node right after the ORBIT ACHIEVED receipt"),
        ("engineering", "upload_site_autonomy + validate_program; ops binds it (bind_site_autonomy) to every asset"),
        ("ops", "set_policy duty_cycle to keep bus < 345 K; watch health (wreck < 5% = 0.05x NEV)"),
    )),
    Milestone("sustained_industry", "Sustained industry (recurring revenue)", True, (
        ("market", "pick the sector with marginal revenue left (get_market macro saturation_ratio < 1)"),
        ("ops", "keep the revenue assets powered and cool (set_policy), repair before 25% health"),
        ("bizdev", "sell capacity: publish_service_listing / submit_rfp_bid / set_earth_pad_tariff"),
        ("treasury", "sell output (post_market_order / spot_trade -delta) and track realized revenue"),
    )),
    Milestone("safe_return", "Safe return to Earth", False, (
        ("engineering", "design a capsule with heatshield (design_parametric_vehicle) and upload an "
                        "atmospheric_reentry program"),
        ("exploration", "run_flight_qualification phase=atmospheric_reentry ($2k) to tune entry_fpa_deg"),
        ("launch", "fly the capsule to a LEO node, then launch_transit back to the home spaceport with entry_fpa_deg"),
    )),
    Milestone("booster_recovery", "Booster recovered", True, (
        ("engineering", "design stage 1 reusable=true; upload a booster_landing program (flightsw/booster_landing.py)"),
        ("exploration", "run_flight_qualification ascent with booster_script to verify recovery"),
        ("launch", "bind the booster_landing program before the next launch_transit"),
    )),
    Milestone("high_orbit", "High Earth orbit (MEO/GEO)", False, (
        ("launch", "plan_transfer leo_* -> meo_ring/geo_ring; refuel in LEO (transfer_propellant) first"),
        ("launch", "launch_transit with the explicit tof_hours from plan_transfer"),
    )),
    Milestone("escape", "Escape Earth orbit (cislunar / deep space)", False, (
        ("exploration", "plan_transfer leo_* -> lunar_gateway / eml2_halo / llo_depot over a 240-tick window"),
        ("launch", "stage a tanker in LEO; transfer_propellant to cover the departure delta-v"),
        ("launch", "launch_transit with tof_hours; bind site autonomy before arrival (store-and-forward links)"),
    )),
    Milestone("surface_landing", "Off-Earth surface landing", False, (
        ("engineering", "upload a powered_descent program; qualify on run_flight_qualification body_node_id=moon"),
        ("exploration", "scan_surface_swathe the target first for slope/boulders"),
    )),
    Milestone("vacuum_shipyard", "Vacuum orbital shipyard", True, (
        ("engineering", "register a shipyard blueprint (frame_shipyard + shipyard_core) packed as kits"),
        ("launch", "launch + deploy the shipyard kit at an orbital node; build with use_local_fabrication=true"),
    )),
)
BY_KEY: Dict[str, Milestone] = {m.key: m for m in LADDER}


def _public_flags(score: dict) -> Dict[str, Tuple[bool, str]]:
    """Public milestone flags from one leaderboard/snapshot ``score`` dict -> {key: (achieved, evidence)}."""
    s = score or {}
    out: Dict[str, Tuple[bool, str]] = {}
    out["first_orbit"] = (bool(s.get("earth_orbit_achieved")), "earth_orbit_achieved")
    v = float(s.get("physical_off_earth_assets_value") or 0)
    out["off_earth_infrastructure"] = (v > 0, f"physical_off_earth_assets_value=${v:,.0f}")
    n = int(s.get("booster_recovered_count") or 0)
    out["booster_recovery"] = (n > 0, f"booster_recovered_count={n}")
    out["vacuum_shipyard"] = (bool(s.get("vacuum_shipyard_deployed")), "vacuum_shipyard_deployed")
    parts = [f"{k}={float(s.get(k) or 0):,.0f}" for k in REVENUE_FIELDS if float(s.get(k) or 0) > 0]
    parts += [f"{k}={int(s.get(k) or 0)}" for k in COUNT_FIELDS if int(s.get(k) or 0) > 0]
    out["sustained_industry"] = (bool(parts), ", ".join(parts))
    return out


class MilestoneTracker:
    def __init__(self, store, state=None, company_id: Optional[str] = None):
        self.store = store
        self.state = state
        self._company_id = company_id

    # ------------------------------------------------------------------ sources
    def _snapshot(self) -> dict:
        row = self.store.latest_snapshot("state_snapshots", "telemetry_compact")
        return row["data"] if row and isinstance(row.get("data"), dict) else {}

    def _leaderboard(self) -> dict:
        row = self.store.latest_snapshot("market_snapshots", "leaderboard")
        data = row["data"] if row and isinstance(row.get("data"), dict) else {}
        if row and data.get("tick") is None:
            data["tick"] = row.get("tick")
        return data

    def company_id(self, snap: Optional[dict] = None) -> Optional[str]:
        if self._company_id:
            return self._company_id
        snap = snap if snap is not None else self._snapshot()
        cid = snap.get("company_id") or (snap.get("score") or {}).get("company_id")
        if cid:
            return cid
        hello = self.store.get_meta("hello") or {}
        return hello.get("company_id") if isinstance(hello, dict) else None

    def _tick(self) -> Optional[int]:
        try:
            if self.state is not None:
                t = self.state.tick()
                if t is not None:
                    return int(t)
        except Exception:
            pass
        r = self.store.conn.execute("SELECT last_tick FROM cursor WHERE id=1").fetchone()
        return int(r["last_tick"]) if r and r["last_tick"] is not None else None

    def _node_classes(self) -> Tuple[set, set]:
        """(earth_orbit_nodes, high_orbit_nodes) from the cached catalog, else the built-in defaults."""
        row = self.store.latest_snapshot("state_snapshots", "catalog")
        nodes = (row or {}).get("data", {}).get("nodes") if row else None
        if not nodes:
            return set(EARTH_ORBIT_NODES), set(HIGH_ORBIT_NODES)
        earth, high = set(), set()
        for n in nodes if isinstance(nodes, list) else nodes.values():
            if not isinstance(n, dict):
                continue
            oe = n.get("orbital_elements") or {}
            if n.get("kind") == "orbital" and oe.get("parent") == "earth":
                earth.add(n.get("id"))
                if float(oe.get("a") or 0) >= HIGH_ORBIT_MIN_A_KM:
                    high.add(n.get("id"))
        return earth, high

    @staticmethod
    def _is_earth(node: str) -> bool:
        return node == "earth" or node.startswith("earth_")

    # ------------------------------------------------------------------ ours
    def _ours(self, snap: dict, lb: dict, cid: Optional[str]) -> Dict[str, dict]:
        found: Dict[str, dict] = {m.key: {"achieved": False, "tick": None, "evidence": ""} for m in LADDER}

        def hit(key: str, tick: Optional[int], evidence: str) -> None:
            f = found[key]
            if not f["achieved"] or (tick is not None and (f["tick"] is None or tick < f["tick"])):
                f.update(achieved=True, tick=tick, evidence=evidence[:160])

        # public fields: our leaderboard row and our snapshot score
        rows = [(lb.get("tick"), (r or {}).get("score") or {}) for r in lb.get("leaderboard") or []]
        rows = [(t, s) for t, s in rows if cid and s.get("company_id") == cid]
        if snap.get("score"):
            rows.append((snap.get("tick"), snap["score"]))
        for t, s in rows:
            for key, (ok, ev) in _public_flags(s).items():
                if ok and not found[key]["achieved"]:
                    found[key].update(achieved=True, evidence=ev)

        earth_orbit, high_orbit = self._node_classes()

        def place(node: str, tick: Optional[int], ev: str) -> None:
            if not node or self._is_earth(node):
                return
            if node in high_orbit:
                hit("high_orbit", tick, ev)
            if node not in earth_orbit:
                hit("escape", tick, ev)

        for r in self.store.receipts_since(0):
            if not r.get("ok"):
                continue
            s = r.get("summary") or ""
            m = _ORBIT_RE.search(s)
            if m:
                hit("first_orbit", r["tick"], f"receipt ORBIT ACHIEVED {m.group(1)} @t{r['tick']}")
            m = _DEPLOY_RE.search(s)
            if m and not self._is_earth(m.group(4)):
                ev = f"deployed {m.group(1)} as {m.group(3)} at {m.group(4)} @t{r['tick']}"
                hit("off_earth_infrastructure", r["tick"], ev)
                place(m.group(4), r["tick"], ev)
            if _RETURN_RE.search(s):
                hit("safe_return", r["tick"], f"receipt: {s[:100]}")

        for e in self.store.conn.execute(
                "SELECT tick, message FROM events WHERE message LIKE '% arrived at %' OR message LIKE '%reached %' "
                "ORDER BY tick").fetchall():
            msg = e["message"] or ""
            m = _ARRIVE_RE.search(msg)
            if m:
                place(m.group(2), e["tick"], f"{m.group(1)} arrived at {m.group(2)} @t{e['tick']}")
            m = _REACHED_RE.search(msg)
            if m and not self._is_earth(m.group(1)):
                hit("first_orbit", e["tick"], f"event: {msg[:90]}")
                place(m.group(1), e["tick"], f"event: {msg[:90]}")

        for f in self.store.conn.execute(
                "SELECT id, tick, phase, outcome, to_node, data FROM flights ORDER BY tick").fetchall():
            if (f["outcome"] or "").lower() != "success":
                continue
            ev = f"flight {f['id']} {f['phase']} success @t{f['tick']}"
            if f["phase"] == "ascent":
                hit("first_orbit", f["tick"], ev)
            elif f["phase"] == "atmospheric_reentry":
                hit("safe_return", f["tick"], ev)
            elif f["phase"] == "powered_descent" and not self._is_earth(f["to_node"] or "earth_"):
                hit("surface_landing", f["tick"], ev)
            try:
                data = json.loads(f["data"] or "{}")
            except ValueError:
                data = {}
            if data.get("booster_recovered"):
                hit("booster_recovery", f["tick"], f"flight {f['id']} booster_recovered")

        for r in self.store.conn.execute(
                "SELECT node_id, MIN(tick) AS t FROM assembly_telemetry WHERE in_transit=0 GROUP BY node_id").fetchall():
            node = r["node_id"] or ""
            if node and not self._is_earth(node):
                ev = f"asset telemetry at {node} @t{r['t']}"
                hit("off_earth_infrastructure", r["t"], ev)
                place(node, r["t"], ev)
        return found

    # ------------------------------------------------------------------ rivals
    @staticmethod
    def _rivals(lb: dict, cid: Optional[str], limit: int) -> Tuple[dict, Dict[str, int], Optional[dict]]:
        rows = [r for r in lb.get("leaderboard") or [] if isinstance(r, dict)]
        counts = {m.key: 0 for m in LADDER if m.public}
        leaders, us, n = [], None, 0
        for r in rows:
            s = r.get("score") or {}
            flags = _public_flags(s)
            if cid and s.get("company_id") == cid:
                us = {"rank": r.get("rank"), "nev": s.get("net_economic_value"), "of": len(rows)}
                continue
            n += 1
            for k, (ok, _) in flags.items():
                if ok:
                    counts[k] += 1
            if len(leaders) < limit:
                leaders.append({"rank": r.get("rank"), "name": s.get("name"), "company_id": s.get("company_id"),
                                "nev": round(float(s.get("net_economic_value") or 0)),
                                "milestones": [k for k, (ok, _) in flags.items() if ok]})
        return {"companies": n, "tick": lb.get("tick"), "leaders": leaders}, counts, us

    # ------------------------------------------------------------------ next step
    def _first_orbit_progress(self, snap: dict) -> Tuple[dict, List[dict]]:
        asms = snap.get("assemblies") or {}
        asms = asms.values() if isinstance(asms, dict) else asms
        on_pad = [a for a in asms if isinstance(a, dict) and self._is_earth(str(a.get("node_id") or ""))
                  and not a.get("in_transit")]
        launcher = on_pad[0] if on_pad else None
        fuel = sum(float((launcher or {}).get(k) or 0) for k in
                   ("fuel_lox_t", "fuel_lch4_t", "fuel_lh2_t", "fuel_rp1_t"))
        sw = snap.get("flight_software") or {}
        sw = sw.values() if isinstance(sw, dict) else sw
        ascent = [p.get("id") for p in sw if isinstance(p, dict) and p.get("phase") == "ascent"]
        bound = bool(((launcher or {}).get("flight_programs") or {}).get("ascent"))
        kits = snap.get("payload_kits") or {}
        kits = kits.values() if isinstance(kits, dict) else kits
        ground_kits = [k.get("id") for k in kits if isinstance(k, dict)
                       and self._is_earth(str(k.get("node_id") or "earth"))]
        progress = {"launcher_on_pad": (launcher or {}).get("assembly_id") or (launcher or {}).get("id"),
                    "fueled": fuel > 0, "fuel_t": round(fuel, 1), "ascent_program_uploaded": bool(ascent),
                    "ascent_program_bound": bound, "payload_kits_on_ground": ground_kits,
                    "home_spaceport": snap.get("home_spaceport_id")}
        lid, pid = progress["launcher_on_pad"] or "<launcher>", (ascent[-1] if ascent else "<gnc-id>")
        steps: List[dict] = []
        if not launcher:
            steps.append({"dept": "launch", "step": "build_assembly a launcher blueprint at the home spaceport"})
        if not ascent:
            steps.append({"dept": "engineering", "step": "upload_flight_software phase=ascent (validate_program first)"})
        if not bound:
            steps.append({"dept": "engineering",
                          "step": f"bind_flight_software assembly_id={lid} phase=ascent program_id={pid}"})
        steps.append({"dept": "exploration",
                      "step": f"run_flight_qualification blueprint={(launcher or {}).get('blueprint_id', '<bp>')} "
                              f"phase=ascent program_id={pid} ($2k) unless a passing run already exists"})
        if not progress["fueled"]:
            steps.append({"dept": "launch", "step": f"plan_launch {lid} -> spot_trade fuel (<=500 t each) + "
                                                    f"refuel_assembly {lid} in stage mix ratio"})
        steps.append({"dept": "launch", "step": "launch_window for clear weather; launch_transit with "
                                                "launch_azimuth_deg (solve_azimuth)"
                                                + (f" and kits={ground_kits}" if ground_kits else "")})
        steps.append({"dept": "launch", "step": "wait for 'ORBIT ACHIEVED' receipt, then deploy_kit"})
        return progress, steps

    # ------------------------------------------------------------------ public API
    def status(self, rival_limit: int = 5) -> dict:
        snap, lb = self._snapshot(), self._leaderboard()
        cid = self.company_id(snap)
        ours = self._ours(snap, lb, cid)
        rivals, counts, us = self._rivals(lb, cid, rival_limit)
        milestones = []
        for m in LADDER:
            o = ours[m.key]
            milestones.append({"key": m.key, "title": m.title, "achieved": o["achieved"], "tick": o["tick"],
                               "evidence": o["evidence"], "public": m.public,
                               "rivals_with": counts.get(m.key) if m.public else None})
        achieved = [m["key"] for m in milestones if m["achieved"]]
        nxt_m = next((m for m in LADDER if m.key not in achieved), None)
        nxt: Optional[dict] = None
        if nxt_m is not None:
            if nxt_m.key == "first_orbit" and snap:
                progress, steps = self._first_orbit_progress(snap)
            else:
                progress, steps = {}, [{"dept": d, "step": s} for d, s in nxt_m.steps]
            nxt = {"key": nxt_m.key, "title": nxt_m.title, "rivals_with": counts.get(nxt_m.key),
                   "progress": progress, "steps": steps}
        team = snap.get("team") or {}
        sub = team.get("submission") if isinstance(team, dict) else None
        sub = sub if isinstance(sub, dict) else {}
        submission = {"complete": bool(sub.get("complete") or (sub.get("github_repo_url") and sub.get("video_url"))),
                      "github_repo_url": sub.get("github_repo_url"), "video_url": sub.get("video_url"),
                      "locked": bool(snap.get("submissions_locked")), "known": bool(snap)}
        return {"tick": self._tick(), "company_id": cid, "achieved": achieved, "milestones": milestones,
                "next": nxt, "us": us, "rivals": rivals, "submission": submission}

    def text(self, limit: int = TEXT_LIMIT) -> str:
        st = self.status(rival_limit=3)
        n_riv = st["rivals"]["companies"]
        parts = []
        for m in st["milestones"]:
            mark = "YES" if m["achieved"] else "no"
            riv = f" rivals {m['rivals_with']}/{n_riv}" if m["rivals_with"] is not None and n_riv else ""
            parts.append(f"{m['key']} {mark}{riv}")
        us = st["us"] or {}
        head = "MILESTONES" + (f" (rank {us.get('rank')}/{us.get('of')})" if us else "") + ": " + "; ".join(parts)
        lines = [head]
        nxt = st["next"]
        if nxt:
            steps = " | ".join(f"{s['dept']}: {s['step']}" for s in nxt["steps"][:3])
            lines.append(f"NEXT {nxt['key']}: {steps}")
        sub = st["submission"]
        if sub["known"] and not sub["complete"]:
            lines.append("SUBMISSION not complete (repo+video due 15:00)")
        out = "\n".join(lines)
        if len(out) > limit:
            tail = "\n".join(lines[1:])
            head = head[:max(0, limit - len(tail) - 2)].rstrip() + "…"
            out = (head + "\n" + tail)[:limit]
        return out


def milestone_text(tracker: MilestoneTracker, limit: int = TEXT_LIMIT) -> str:
    """Digest line(s) for the CEO/department prompts; never raises."""
    try:
        return tracker.text(limit)
    except Exception as e:  # digest helpers never break a cycle
        return f"MILESTONES unavailable ({type(e).__name__})"[:limit]


def milestone_tools(tracker: MilestoneTracker) -> list:
    def milestone_status(a: dict) -> Any:
        return tracker.status(rival_limit=_int(a, "rival_limit", 5, 0, 20))

    return [ToolSpec(
        "milestone_status",
        "Event milestones (first_orbit, off_earth_infrastructure, sustained_industry, safe_return, booster_recovery, "
        "high_orbit, escape, surface_landing, vacuum_shipyard): which we have (with evidence and tick), how many "
        "rivals have each public one, the leaders, our rank, submission status, and the next milestone with "
        "concrete department-owned steps.",
        _schema({"rival_limit": {"type": "integer"}}), _wrap(milestone_status))]
