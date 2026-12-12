"""Read-only game-state facade for the agent.

Everything comes from the SQLite store the ingestor keeps filling.  The only
metered call is the compact telemetry pull, which is cached in
``state_snapshots`` ('telemetry_compact') and pulled at most once per
``SNAPSHOT_EVERY_TICKS`` ticks (2 free compact pulls / 16 ticks server-side),
exactly like ``ControlDaemon._snapshot``.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Optional

from ..client import ApiError, SpaceRaceClient
from ..db import Store

log = logging.getLogger("groundseg.agent.state")

SNAPSHOT_EVERY_TICKS = 9
# when no pulse has arrived yet the tick is unknown: rate-limit by wall clock (~2.5 s/tick)
SNAPSHOT_MIN_SECONDS_NO_TICK = 30.0
# the catalog is a free GET; refresh the cached copy when it is this many ticks old
CATALOG_MAX_AGE_TICKS = 500

DOC_PATHS = {
    "skill": "/SKILL.md",
    "protocol": "/docs/protocol",
    "actions": "/docs/actions",
    "physics": "/docs/physics",
    "flight-vm": "/docs/flight-vm",
}
MARKET_SOURCES = ("leaderboard", "listings", "macro", "orderbook", "rfps")


class GameState:
    def __init__(self, store: Store, client: SpaceRaceClient):
        self.store = store
        self.client = client
        if str(store.path) == ":memory:":
            self.docs_dir = Path("data") / "docs"
        else:
            self.docs_dir = store.path.parent / "docs"

    # ------------------------------------------------------------ pulse
    def pulse(self) -> Optional[dict]:
        return self.store.latest_pulse()

    def tick(self) -> Optional[int]:
        p = self.pulse()
        if p and p.get("tick") is not None:
            return int(p["tick"])
        r = self.store.conn.execute("SELECT last_tick FROM cursor WHERE id=1").fetchone()
        return int(r["last_tick"]) if r and r["last_tick"] is not None else None

    def cash(self) -> Optional[float]:
        p = self.pulse()
        if not p or p.get("cash") is None:
            return None
        return float(p["cash"])

    # --------------------------------------------------------- snapshot
    def snapshot(self, force: bool = False) -> Optional[dict]:
        """Compact telemetry, served from cache unless >= SNAPSHOT_EVERY_TICKS old (or ``force``)."""
        tick = self.tick()
        last = self.store.latest_snapshot("state_snapshots", "telemetry_compact")
        if last and not force:
            if tick is not None and last["tick"] is not None:
                if tick - int(last["tick"]) < SNAPSHOT_EVERY_TICKS:
                    return last["data"]
            elif time.time() - float(last["fetched_at"]) < SNAPSHOT_MIN_SECONDS_NO_TICK:
                return last["data"]
        try:
            snap = self.client.telemetry_compact()
        except (ApiError, OSError) as e:
            log.error("compact snapshot failed: %s", e)
            return last["data"] if last else None
        if not isinstance(snap, dict):
            return last["data"] if last else None
        snap_tick = snap.get("tick") if snap.get("tick") is not None else tick
        self.store.snapshot("state_snapshots", snap_tick, "telemetry_compact", snap)
        if snap.get("dsn_downlink_fee_charged"):
            log.warning("DSN fee charged on snapshot: %s", snap.get("dsn_downlink_fee_charged"))
        return snap

    def cached_snapshot(self) -> Optional[dict]:
        """Latest stored compact snapshot without ever pulling (may be stale)."""
        last = self.store.latest_snapshot("state_snapshots", "telemetry_compact")
        return last["data"] if last else None

    # ---------------------------------------------------- free reference
    def catalog(self) -> dict:
        cached = self.store.latest_snapshot("state_snapshots", "catalog")
        tick = self.tick()
        if cached:
            age_ok = tick is None or cached["tick"] is None or tick - int(cached["tick"]) < CATALOG_MAX_AGE_TICKS
            if age_ok:
                return cached["data"]
        try:
            cat = self.client.catalog()
        except (ApiError, OSError) as e:
            if cached:
                log.warning("catalog refresh failed, using cached copy: %s", e)
                return cached["data"]
            raise
        self.store.snapshot("state_snapshots", cat.get("tick", tick), "catalog", cat)
        return cat

    def schema(self) -> dict:
        cached = self.store.latest_snapshot("state_snapshots", "schema")
        if cached:
            return cached["data"]
        sch = self.client._request("GET", "/v1/schema")
        self.store.snapshot("state_snapshots", self.tick(), "schema", sch)
        return sch

    def market(self, source: str) -> Optional[dict]:
        """Latest ingested market snapshot payload (``tick`` added when missing)."""
        if source not in MARKET_SOURCES:
            raise ValueError(f"unknown market source {source!r}; one of {', '.join(MARKET_SOURCES)}")
        row = self.store.latest_snapshot("market_snapshots", source)
        if not row:
            return None
        data = row["data"]
        if isinstance(data, dict):
            data.setdefault("tick", row["tick"])
            data.setdefault("_fetched_at", row["fetched_at"])
        return data

    # ----------------------------------------------------------- assets
    def asset_latest(self) -> dict[str, dict]:
        rows = self.store.conn.execute(
            "SELECT a.assembly_id, a.tick, a.data FROM assembly_telemetry a JOIN ("
            " SELECT assembly_id, MAX(tick) AS t FROM assembly_telemetry GROUP BY assembly_id) m"
            " ON a.assembly_id = m.assembly_id AND a.tick = m.t ORDER BY a.assembly_id, a.seq").fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            d = json.loads(r["data"])
            d["tick"] = r["tick"]
            out[r["assembly_id"]] = d
        # Only assets the game still reports: scrapped, destroyed or reset assets must not look alive.
        pulse = self.store.latest_pulse()
        if isinstance(pulse, dict) and isinstance(pulse.get("assemblies"), list):
            live = {a.get("assembly_id") for a in pulse["assemblies"] if isinstance(a, dict)}
            out = {k: v for k, v in out.items() if k in live}
        return out

    def asset_series(self, assembly_id: str, limit: int = 200) -> list[dict]:
        rows = self.store.conn.execute(
            "SELECT tick, data FROM assembly_telemetry WHERE assembly_id=? ORDER BY tick DESC, seq DESC LIMIT ?",
            (assembly_id, max(1, int(limit)))).fetchall()
        out = []
        for r in reversed(rows):
            d = json.loads(r["data"])
            d["tick"] = r["tick"]
            out.append(d)
        return out

    # ------------------------------------------------- events, receipts
    def events(self, since_tick: int, category: Optional[str] = None, limit: int = 50) -> list[dict]:
        q = "SELECT tick, severity, category, message FROM events WHERE tick >= ?"
        args: list[Any] = [int(since_tick)]
        if category:
            q += " AND category = ?"
            args.append(category)
        q += " ORDER BY tick DESC, seq DESC LIMIT ?"
        args.append(max(1, int(limit)))
        return [dict(r) for r in reversed(self.store.conn.execute(q, args).fetchall())]

    def receipts(self, since_tick: int, limit: int = 50) -> list[dict]:
        rows = self.store.receipts_since(int(since_tick))[-max(1, int(limit)):]
        out = []
        for r in rows:
            d: dict = {}
            try:
                extra = json.loads(r.get("data") or "{}")
                if isinstance(extra, dict):
                    d.update(extra)
            except ValueError:
                pass
            d.update({"tick": r["tick"], "ok": bool(r["ok"]), "summary": r["summary"],
                      "created_id": r["created_id"], "command_id": r["command_id"]})
            out.append(d)
        return out

    # ------------------------------------------------------------- docs
    def doc(self, name: str) -> str:
        if name not in DOC_PATHS:
            raise ValueError(f"unknown doc {name!r}; one of {', '.join(DOC_PATHS)}")
        path = Path(self.docs_dir) / f"{name}.md"
        if path.exists():
            return path.read_text(encoding="utf-8")
        text = self.client.get_text(DOC_PATHS[name])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError as e:  # cache is best-effort
            log.warning("could not cache doc %s: %s", name, e)
        return text
