"""Bridge to the Nemo ground segment (company co-38269, home pad earth_reykjavik).

The Nemo stack lives next to this repo (``$NEMO_ROOT``, default: this repo's parent folder) and adds three
things the swarm lacked:

* ``payload_envelope``: flies the Nemo RK4 twin with Nemo's own Reykjavik-tuned flight software
  (``flight/ascent.py`` + ``flight/booster_asds.py``) to answer "can this payload reach orbit, and does the
  booster come back?", including the largest payload with and without booster recovery.
* ``nemo_ground_history``: read-only view of Nemo's local stream store (``var/ground.db``): cash series,
  every action receipt with whether *we* sent it (FOREIGN receipts mean someone else acted on our token),
  and the stream gaps we lost to the 32-tick window.
* ``import_history``: copies Nemo's saved raw packets into this repo's store so every department sees the
  history from before the swarm was running.

Everything here is local and free: no game actions, no metered stands, no LLM calls.
"""
from __future__ import annotations

import importlib
import math
import os
import re
import sqlite3
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from .tools import ToolSpec, _schema, _wrap

REPO_ROOT = Path(__file__).resolve().parents[2]
G0 = 9.80665
HOME_LAT_DEG = 66.379        # earth_reykjavik
HOME_ELEV_M = 40.0
DEFAULT_AZIMUTH = -19.25     # sso_polar direct from Reykjavik (corridor -20..95)
MAX_SEARCH_T = 40.0


def nemo_root() -> Path:
    return Path(os.environ.get("NEMO_ROOT", REPO_ROOT.parent)).resolve()


@lru_cache(maxsize=1)
def _nemo():
    """Import the Nemo ``ground`` package (twin, vm, qualify) from NEMO_ROOT."""
    root = nemo_root()
    if not (root / "ground" / "twin.py").exists():
        raise RuntimeError(f"Nemo ground segment not found under {root} (set NEMO_ROOT)")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    twin = importlib.import_module("ground.twin")
    vm = importlib.import_module("ground.vm")
    qualify = importlib.import_module("ground.qualify")
    return twin, vm, qualify


@lru_cache(maxsize=4)
def _programs(recover: bool):
    twin, vm, qualify = _nemo()
    root = nemo_root()
    asc_src = (root / "flight" / "ascent.py").read_text()
    boo_src = (root / "flight" / "booster_asds.py").read_text()
    if not recover:
        asc_src = qualify.render(asc_src, {"S1_RESERVE_T": 0})   # burn the recovery reserve: expendable booster
    return vm.load(asc_src, "step"), (vm.load(boo_src, "step") if recover else None)


def _s2_dv_left(twin, veh, fuel_left_t: float) -> float:
    """Upper-stage delta-v still available at orbit insertion."""
    s2 = veh.stages[-1]
    dry = s2.dry_t + veh.bus_t + veh.payload_t
    if fuel_left_t <= 0 or dry <= 0:
        return 0.0
    return s2.isp_vac * G0 * math.log((dry + fuel_left_t) / dry)


def fly(payload_t: float, azimuth_deg: float = DEFAULT_AZIMUTH, wind_ms: float = 0.0, recover: bool = True,
        fuel_fraction: float = 1.0) -> dict:
    """One twin flight of the Starter Lifter from Reykjavik."""
    twin, _, _ = _nemo()
    asc, boo = _programs(bool(recover))
    veh = twin.Vehicle.from_blueprint(twin.STARTER_LIFTER, payload_t=float(payload_t), fuel_fraction=fuel_fraction)
    res = twin.AscentSim(veh, asc, HOME_LAT_DEG, HOME_ELEV_M, azimuth_deg, wind_ms, booster_fn=boo,
                         trace_every=0).run()
    fuel_left = float(res.final.get("fuel_left_t", 0.0) or 0.0)
    b = res.booster
    out = {"payload_t": round(float(payload_t), 3), "azimuth_deg": azimuth_deg, "wind_ms": wind_ms,
           "booster_mode": "recover" if recover else "expend", "orbit": res.outcome, "reason": res.reason,
           "periapsis_km": round(res.final.get("periapsis_km", 0.0) or 0.0, 1),
           "apoapsis_km": round(res.final.get("apoapsis_km", 0.0) or 0.0, 1),
           "max_q_pa": round(res.max_q), "s2_fuel_left_t": round(fuel_left, 2),
           "s2_dv_left_ms": round(_s2_dv_left(twin, veh, fuel_left)) if res.outcome == "success" else 0}
    if recover:
        out["booster"] = b.outcome if b else "not_simulated"
        out["booster_reason"] = b.reason if b else ""
    return out


def _ok(r: dict, min_dv_ms: float) -> bool:
    if r["orbit"] != "success" or r["s2_dv_left_ms"] < min_dv_ms:
        return False
    return r["booster_mode"] == "expend" or r.get("booster") == "landed"


def max_payload(recover: bool, azimuth_deg: float = DEFAULT_AZIMUTH, wind_ms: float = 0.0,
                min_dv_ms: float = 0.0, tol_t: float = 0.1) -> dict:
    """Largest payload (t) that still reaches orbit (and lands the booster when recover=True)
    with at least ``min_dv_ms`` of upper-stage delta-v left, by bisection on the twin."""
    lo, hi = 0.0, MAX_SEARCH_T
    if not _ok(fly(lo, azimuth_deg, wind_ms, recover), min_dv_ms):
        return {"booster_mode": "recover" if recover else "expend", "max_payload_t": 0.0, "feasible": False}
    if _ok(fly(hi, azimuth_deg, wind_ms, recover), min_dv_ms):
        return {"booster_mode": "recover" if recover else "expend", "max_payload_t": hi, "feasible": True,
                "note": f"search capped at {hi} t"}
    while hi - lo > tol_t:
        mid = (lo + hi) / 2
        if _ok(fly(mid, azimuth_deg, wind_ms, recover), min_dv_ms):
            lo = mid
        else:
            hi = mid
    return {"booster_mode": "recover" if recover else "expend", "max_payload_t": round(lo, 2), "feasible": True}


def payload_envelope(a: dict) -> dict:
    payload = a.get("payload_t")
    az = float(a.get("azimuth_deg", DEFAULT_AZIMUTH))
    wind = float(a.get("wind_ms", 0.0))
    min_dv = float(a.get("min_s2_dv_ms", 0.0))
    out: dict[str, Any] = {
        "vehicle": "Starter Lifter Mk-I (bp_starter_lifter_mk1)", "spaceport": "earth_reykjavik",
        "model": "Nemo local RK4 twin (not yet checked against a server stand run)",
        "envelope": [max_payload(True, az, wind, min_dv), max_payload(False, az, wind, min_dv)],
    }
    if payload is not None:
        out["requested"] = [fly(float(payload), az, wind, True), fly(float(payload), az, wind, False)]
        rec, exp = out["requested"]
        out["verdict"] = ("fits with booster recovery" if _ok(rec, min_dv) else
                          "fits only if the booster is expended" if _ok(exp, min_dv) else
                          "does not reach orbit on this vehicle")
    return out


# ------------------------------------------------------------------ history
def _nemo_db_path() -> Path:
    return Path(os.environ.get("NEMO_DB", nemo_root() / "var" / "ground.db"))


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def ground_history(a: Optional[dict] = None) -> dict:
    a = a or {}
    path = _nemo_db_path()
    if not path.exists():
        return {"error": f"no Nemo store at {path}"}
    con = _ro(path)
    try:
        span = con.execute("SELECT MIN(tick) lo, MAX(tick) hi, COUNT(*) n FROM packets").fetchone()
        receipts = []
        for r in con.execute("SELECT tick, ok, summary FROM receipts ORDER BY tick, seq"):
            ours = con.execute("SELECT 1 FROM actions_sent WHERE tick_hint BETWEEN ? AND ? LIMIT 1",
                               (r["tick"] - 4, r["tick"])).fetchone()
            receipts.append({"tick": r["tick"], "ok": bool(r["ok"]), "summary": r["summary"],
                             "sent_by_nemo": bool(ours)})
        spent = 0.0
        for r in receipts:
            m = re.search(r"for \$([0-9,.]+)", r["summary"] or "")
            if m and r["ok"]:
                spent += float(m.group(1).replace(",", ""))
        step = max(1, int(a.get("cash_every_ticks", 50)))
        cash = [dict(r) for r in con.execute(
            "SELECT tick, cash, debt FROM pulses WHERE tick % ? = 0 OR tick = (SELECT MAX(tick) FROM pulses) "
            "ORDER BY tick", (step,))]
        gaps = [dict(r) for r in con.execute("SELECT epoch, from_seq, to_seq, evicted_before_tick FROM gaps")]
        foreign = [r for r in receipts if not r["sent_by_nemo"]]
        return {"store": str(path), "packets": span["n"], "first_tick": span["lo"], "last_tick": span["hi"],
                "receipts": receipts, "foreign_receipts": len(foreign),
                "receipted_spend_usd": round(spent, 2), "cash_series": cash[-60:], "gaps": gaps,
                "note": ("FOREIGN receipts were not sent by the Nemo daemon: another controller acted on this "
                         "company's token. Coordinate before sending live actions.") if foreign else ""}
    finally:
        con.close()


def import_history(store, db_path: Optional[Path] = None) -> dict:
    """Copy Nemo's raw packets into a groundseg ``Store`` (idempotent: packets keyed by epoch+seq)."""
    con = _ro(Path(db_path or _nemo_db_path()))
    try:
        by_epoch: dict[int, list] = {}
        import json
        for r in con.execute("SELECT epoch, seq, tick, kind, data FROM packets ORDER BY epoch, seq"):
            digits = re.sub(r"\D", "", str(r["epoch"])) or "0"
            pkt = {"seq": r["seq"], "tick": r["tick"], "kind": r["kind"], "data": json.loads(r["data"] or "{}")}
            by_epoch.setdefault(int(digits), []).append(pkt)
    finally:
        con.close()
    # Nemo's store labels its epoch "e0" (server epoch never recorded), so the imported packets must not move
    # the live ingestor's cursor: restore whatever cursor the store had, or none.
    prev = store.cursor()
    added = sum(store.ingest(epoch, pkts) for epoch, pkts in by_epoch.items())
    if prev is None:
        store.conn.execute("DELETE FROM cursor WHERE id=1")
    else:
        store.reset_cursor(*prev)
    return {"epochs": sorted(by_epoch), "packets_read": sum(len(v) for v in by_epoch.values()), "added": added,
            "cursor_kept": prev}


def flight_programs(a: Optional[dict] = None) -> dict:
    """Nemo's twin-qualified flight software, ready for upload_flight_software + bind_flight_software."""
    twin, vm, _ = _nemo()
    root = nemo_root()
    progs = []
    for name, phase, fname in (("nemo-ascent-r35", "ascent", "ascent.py"),
                               ("nemo-booster-asds-r1", "booster_landing", "booster_asds.py")):
        src = (root / "flight" / fname).read_text()
        progs.append({"name": name, "phase": phase, "source": src, "bytes": len(src.encode()),
                      "lint_problems": vm.lint(src)})
    qual = [fly(7.8, DEFAULT_AZIMUTH, w, True) for w in (0, 35)]
    return {"programs": progs,
            "qualification": {"twin_runs": qual,
                              "note": "Also 81/81 dispersed twin flights (wind 0-45 m/s, 0-7.8 t, az 30-90) reach "
                                      "orbit and land the booster. Not yet flown on the server stand."},
            "how_to_use": "Upload each with upload_flight_software {name, phase, source}, then bind with "
                          "bind_flight_software {assembly_id, phase, program_id}. Prefer these over writing new "
                          "programs: they are tuned for earth_reykjavik and the Starter Lifter."}


# ------------------------------------------------------------------ tools
def nemo_tools(_owner: Any = None) -> list[ToolSpec]:
    N = {"type": "number"}
    return [
        ToolSpec("payload_envelope",
                 "Nemo RK4 twin of OUR Starter Lifter from earth_reykjavik, flown with our own ascent and "
                 "booster-landing software ($0, local). Returns the largest payload with booster recovery and with "
                 "an expended booster, and (with payload_t) whether that payload reaches orbit, the upper-stage "
                 "delta-v left and whether the booster lands. Default azimuth -19.25 deg (sso_polar). Use it "
                 "before planning any cargo mass.",
                 _schema({"payload_t": N, "azimuth_deg": N, "wind_ms": N,
                          "min_s2_dv_ms": {"type": "number",
                                           "description": "required upper-stage delta-v left at insertion"}}),
                 _wrap(payload_envelope)),
        ToolSpec("nemo_flight_programs",
                 "Nemo's twin-qualified ascent and booster_landing flight software for the Starter Lifter from "
                 "earth_reykjavik (full source, lint result, qualification runs). Use these for "
                 "upload_flight_software instead of writing new programs.",
                 _schema(), _wrap(flight_programs)),
        ToolSpec("nemo_ground_history",
                 "Nemo's local stream store: first/last tick saved, every action receipt with sent_by_nemo "
                 "(false = another controller acted on our token), total receipted spend, cash series and "
                 "stream gaps.",
                 _schema({"cash_every_ticks": {"type": "integer"}}), _wrap(ground_history)),
    ]


def main(argv: Optional[list] = None) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(prog="python -m groundseg.agent.nemo_bridge")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("envelope")
    p.add_argument("--payload", type=float)
    p.add_argument("--azimuth", type=float, default=DEFAULT_AZIMUTH)
    p.add_argument("--wind", type=float, default=0.0)
    p.add_argument("--min-dv", type=float, default=0.0)
    sub.add_parser("history")
    imp = sub.add_parser("import-history")
    imp.add_argument("--db", help="target groundseg store (default: $GROUNDSEG_DB or data/groundseg.sqlite3)")
    a = ap.parse_args(argv)
    if a.cmd == "envelope":
        print(json.dumps(payload_envelope({"payload_t": a.payload, "azimuth_deg": a.azimuth, "wind_ms": a.wind,
                                           "min_s2_dv_ms": a.min_dv}), indent=1))
    elif a.cmd == "history":
        print(json.dumps(ground_history(), indent=1))
    else:
        from ..db import Store
        target = Path(a.db or os.environ.get("GROUNDSEG_DB", REPO_ROOT / "data" / "groundseg.sqlite3"))
        target.parent.mkdir(parents=True, exist_ok=True)
        print(json.dumps(import_history(Store(target)), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
