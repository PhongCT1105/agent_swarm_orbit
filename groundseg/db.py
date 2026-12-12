"""Persistent ground-segment store (SQLite, WAL).

Every CompanyStreamPacket is stored idempotently keyed by (stream_epoch, seq);
the cursor is advanced in the same transaction, so a crash can never record a
cursor ahead of persisted data.  Ephemeral kinds (geo-scans, flights, receipts,
fills, events, DMs) are also normalised into query-friendly tables because the
server evicts them after 16 ticks.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS cursor (id INTEGER PRIMARY KEY CHECK (id = 1), stream_epoch INTEGER NOT NULL,
    last_seq INTEGER NOT NULL, last_tick INTEGER, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS epochs (stream_epoch INTEGER PRIMARY KEY, first_seen_at REAL NOT NULL, hello TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS gaps (id INTEGER PRIMARY KEY AUTOINCREMENT, stream_epoch INTEGER NOT NULL, from_seq INTEGER NOT NULL,
    to_seq INTEGER NOT NULL, reason TEXT NOT NULL, detected_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS packets (stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
    kind TEXT NOT NULL, data TEXT NOT NULL, received_at REAL NOT NULL, PRIMARY KEY (stream_epoch, seq));
CREATE INDEX IF NOT EXISTS packets_kind_tick ON packets(kind, tick);
CREATE TABLE IF NOT EXISTS telemetry_pulses (stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
    cash REAL, credit_debt REAL, beamed_power_revenue_usd REAL, orbital_compute_revenue_usd REAL,
    clearance TEXT, wind_shear_ms REAL, next_clear_eta_ticks INTEGER, in_transit_count INTEGER, command_queue_len INTEGER,
    home_weather TEXT, PRIMARY KEY (stream_epoch, seq));
CREATE INDEX IF NOT EXISTS pulses_tick ON telemetry_pulses(tick);
CREATE TABLE IF NOT EXISTS assembly_telemetry (stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
    assembly_id TEXT NOT NULL, node_id TEXT, link_tier TEXT, in_transit INTEGER, data TEXT NOT NULL,
    PRIMARY KEY (stream_epoch, seq, assembly_id));
CREATE INDEX IF NOT EXISTS asm_tel ON assembly_telemetry(assembly_id, tick);
CREATE TABLE IF NOT EXISTS action_receipts (stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
    ok INTEGER, summary TEXT, created_id TEXT, command_id TEXT, data TEXT NOT NULL, PRIMARY KEY (stream_epoch, seq));
CREATE TABLE IF NOT EXISTS queued_commands (command_id TEXT PRIMARY KEY, target_node TEXT, queued_tick INTEGER,
    queued_for_pass_tick INTEGER, execute_tick INTEGER, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS geoscan_cells (body_id TEXT NOT NULL, lat_deg REAL NOT NULL, lon_deg REAL NOT NULL,
    scanned_tick INTEGER NOT NULL, noise_sigma REAL, grades TEXT, terrain_slope_deg REAL, boulder_hazard REAL,
    horizon_sun_mask REAL, co2_atm_available INTEGER, data TEXT NOT NULL,
    PRIMARY KEY (body_id, lat_deg, lon_deg, scanned_tick));
CREATE TABLE IF NOT EXISTS assay_discoveries (stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
    node_id TEXT, survey_level INTEGER, data TEXT NOT NULL, PRIMARY KEY (stream_epoch, seq));
CREATE TABLE IF NOT EXISTS flights (id TEXT PRIMARY KEY, tick INTEGER, assembly_id TEXT, phase TEXT, outcome TEXT,
    diagnostic TEXT, from_node TEXT, to_node TEXT, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS order_fills (id TEXT PRIMARY KEY, tick INTEGER, node_id TEXT, commodity TEXT, buyer_id TEXT,
    seller_id TEXT, price REAL, quantity REAL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
    severity TEXT, category TEXT, message TEXT, data TEXT NOT NULL, PRIMARY KEY (stream_epoch, seq));
CREATE TABLE IF NOT EXISTS dms (id TEXT PRIMARY KEY, tick INTEGER, sender_id TEXT, topic TEXT, body TEXT, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS market_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, tick INTEGER, source TEXT NOT NULL,
    data TEXT NOT NULL, fetched_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS market_src_tick ON market_snapshots(source, tick);
CREATE TABLE IF NOT EXISTS state_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, tick INTEGER, kind TEXT NOT NULL,
    data TEXT NOT NULL, fetched_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (idempotency_key TEXT PRIMARY KEY, created_tick INTEGER, intent TEXT, actions TEXT NOT NULL,
    status TEXT NOT NULL, http_status INTEGER, response TEXT, created_at REAL NOT NULL, sent_at REAL);
"""


def _j(x: Any) -> str:
    return json.dumps(x, separators=(",", ":"), sort_keys=True)


class _Result:
    """A fully fetched cursor result, safe to read after the connection lock is released."""
    __slots__ = ("_rows", "_i", "lastrowid", "rowcount", "description")

    def __init__(self, cur: sqlite3.Cursor):
        self._rows = cur.fetchall() if cur.description is not None else []
        self._i = 0
        self.lastrowid, self.rowcount, self.description = cur.lastrowid, cur.rowcount, cur.description

    def fetchone(self):
        if self._i >= len(self._rows):
            return None
        self._i += 1
        return self._rows[self._i - 1]

    def fetchall(self):
        rest, self._i = self._rows[self._i:], len(self._rows)
        return rest

    def __iter__(self):
        return iter(self.fetchall())


class LockedConnection:
    """Thread-safe wrapper around one sqlite3 connection shared by the organization's department
    threads. Every statement runs under a re-entrant lock and its rows are fetched before the lock
    is released, so threads never read each other's cursors. A thread that opens a transaction
    (BEGIN ...) keeps the lock until COMMIT/ROLLBACK, so other threads cannot interleave inside it."""

    def __init__(self, raw: sqlite3.Connection):
        self._raw = raw
        self._lock = threading.RLock()

    def execute(self, sql: str, params=()):
        head = sql.lstrip()[:8].upper()
        if head.startswith("BEGIN"):
            self._lock.acquire()  # held until COMMIT/ROLLBACK by this thread
            try:
                return _Result(self._raw.execute(sql, params))
            except BaseException:
                self._lock.release()
                raise
        with self._lock:
            res = _Result(self._raw.execute(sql, params))
        if head.startswith("COMMIT") or head.startswith("ROLLBACK") or head.startswith("END"):
            try:
                self._lock.release()
            except RuntimeError:
                pass  # COMMIT without a BEGIN taken through this wrapper
        return res

    def executemany(self, sql: str, seq):
        with self._lock:
            return _Result(self._raw.executemany(sql, seq))

    def executescript(self, script: str):
        with self._lock:
            return self._raw.executescript(script)

    def __getattr__(self, name):
        return getattr(self._raw, name)


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(str(path), timeout=30.0, isolation_level=None, check_same_thread=False)
        raw.row_factory = sqlite3.Row
        self.conn = LockedConnection(raw)
        self.conn.executescript(SCHEMA)

    def close(self) -> None:
        self.conn.close()

    # ---------------------------------------------------------------- meta
    def set_meta(self, key: str, value: Any) -> None:
        self.conn.execute("INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                          "value=excluded.value, updated_at=excluded.updated_at", (key, _j(value), time.time()))

    def get_meta(self, key: str, default: Any = None) -> Any:
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    # -------------------------------------------------------------- cursor
    def cursor(self) -> Optional[Tuple[int, int]]:
        r = self.conn.execute("SELECT stream_epoch, last_seq FROM cursor WHERE id=1").fetchone()
        return (r["stream_epoch"], r["last_seq"]) if r else None

    def reset_cursor(self, epoch: int, last_seq: int = 0) -> None:
        self.conn.execute("INSERT INTO cursor(id,stream_epoch,last_seq,last_tick,updated_at) VALUES(1,?,?,NULL,?) "
                          "ON CONFLICT(id) DO UPDATE SET stream_epoch=excluded.stream_epoch, last_seq=excluded.last_seq, "
                          "updated_at=excluded.updated_at", (epoch, last_seq, time.time()))

    def record_epoch(self, epoch: int, hello: dict) -> None:
        self.conn.execute("INSERT OR IGNORE INTO epochs(stream_epoch, first_seen_at, hello) VALUES(?,?,?)",
                          (epoch, time.time(), _j(hello)))

    def record_gap(self, epoch: int, from_seq: int, to_seq: int, reason: str) -> None:
        self.conn.execute("INSERT INTO gaps(stream_epoch, from_seq, to_seq, reason, detected_at) VALUES(?,?,?,?,?)",
                          (epoch, from_seq, to_seq, reason, time.time()))

    # ------------------------------------------------------------- packets
    def ingest(self, epoch: int, packets: Iterable[dict]) -> int:
        """Persist packets + derived rows + cursor atomically.  Returns count of new packets."""
        new = 0
        now = time.time()
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            cur = c.execute("SELECT stream_epoch, last_seq FROM cursor WHERE id=1").fetchone()
            last_seq = cur["last_seq"] if cur and cur["stream_epoch"] == epoch else 0
            last_tick = None
            for p in sorted(packets, key=lambda p: p.get("seq", 0)):
                if "seq" not in p:
                    continue
                seq, tick, kind, data = int(p["seq"]), int(p.get("tick", 0)), p.get("kind", "?"), p.get("data", {})
                res = c.execute("INSERT OR IGNORE INTO packets(stream_epoch,seq,tick,kind,data,received_at) "
                                "VALUES(?,?,?,?,?,?)", (epoch, seq, tick, kind, _j(data), now))
                if res.rowcount:
                    new += 1
                    self._derive(epoch, seq, tick, kind, data)
                if seq > last_seq:
                    last_seq, last_tick = seq, tick
            c.execute("INSERT INTO cursor(id,stream_epoch,last_seq,last_tick,updated_at) VALUES(1,?,?,?,?) "
                      "ON CONFLICT(id) DO UPDATE SET stream_epoch=excluded.stream_epoch, last_seq=excluded.last_seq, "
                      "last_tick=COALESCE(excluded.last_tick, cursor.last_tick), updated_at=excluded.updated_at",
                      (epoch, last_seq, last_tick, now))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        return new

    def _derive(self, epoch: int, seq: int, tick: int, kind: str, d: dict) -> None:
        c = self.conn
        if kind == "telemetry_pulse":
            w = d.get("home_weather") or {}
            c.execute("INSERT OR IGNORE INTO telemetry_pulses VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (epoch, seq, tick, d.get("cash"), d.get("credit_debt"), d.get("beamed_power_revenue_usd"),
                       d.get("orbital_compute_revenue_usd"), w.get("clearance"), w.get("wind_shear_ms"),
                       w.get("next_clear_eta_ticks"), d.get("in_transit_count"), d.get("command_queue_len"), _j(w)))
            for a in d.get("assemblies") or []:
                c.execute("INSERT OR IGNORE INTO assembly_telemetry VALUES(?,?,?,?,?,?,?,?)",
                          (epoch, seq, tick, a.get("assembly_id"), a.get("node_id"), a.get("link_tier"),
                           int(bool(a.get("in_transit"))), _j(a)))
        elif kind == "action_receipt":
            c.execute("INSERT OR IGNORE INTO action_receipts VALUES(?,?,?,?,?,?,?,?)",
                      (epoch, seq, tick, int(bool(d.get("ok"))), d.get("summary"), d.get("created_id"),
                       d.get("command_id"), _j(d)))
            if d.get("command_id"):
                self._queued(d)
        elif kind == "command_queued":
            self._queued(d)
        elif kind == "recon_geoscan":
            for cell in d.get("cells") or []:
                c.execute("INSERT OR REPLACE INTO geoscan_cells VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (cell.get("body_id", d.get("body_id")), cell.get("lat_deg"), cell.get("lon_deg"),
                           cell.get("scanned_tick", tick), cell.get("noise_sigma"), _j(cell.get("grades")),
                           cell.get("terrain_slope_deg"), cell.get("boulder_hazard"), cell.get("horizon_sun_mask"),
                           int(bool(cell.get("co2_atm_available"))), _j(cell)))
        elif kind == "assay_discovery":
            c.execute("INSERT OR IGNORE INTO assay_discoveries VALUES(?,?,?,?,?,?)",
                      (epoch, seq, tick, d.get("node_id"), d.get("survey_level"), _j(d)))
        elif kind == "flight_playback":
            c.execute("INSERT OR REPLACE INTO flights VALUES(?,?,?,?,?,?,?,?,?)",
                      (d.get("id") or f"flt-{epoch}-{seq}", d.get("tick", tick), d.get("assembly_id"), d.get("phase"),
                       d.get("outcome"), d.get("diagnostic"), d.get("from_node"), d.get("to_node"), _j(d)))
        elif kind == "order_fill":
            c.execute("INSERT OR IGNORE INTO order_fills VALUES(?,?,?,?,?,?,?,?,?)",
                      (d.get("id") or f"fill-{epoch}-{seq}", d.get("tick", tick), d.get("node_id"), d.get("commodity"),
                       d.get("buyer_id"), d.get("seller_id"), d.get("price"), d.get("quantity"), _j(d)))
        elif kind == "event":
            c.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?)",
                      (epoch, seq, tick, d.get("severity"), d.get("category"), d.get("message"), _j(d)))
        elif kind == "dm_received":
            c.execute("INSERT OR IGNORE INTO dms VALUES(?,?,?,?,?,?)",
                      (d.get("id") or f"dm-{epoch}-{seq}", d.get("tick", tick), d.get("sender_id"), d.get("topic"),
                       d.get("body"), _j(d)))

    def _queued(self, d: dict) -> None:
        self.conn.execute("INSERT OR REPLACE INTO queued_commands VALUES(?,?,?,?,?,?)",
                          (d.get("command_id"), d.get("target_node"), d.get("queued_tick"), d.get("queued_for_pass_tick"),
                           d.get("execute_tick"), _j(d)))

    # ------------------------------------------------------------- market
    def snapshot(self, table: str, tick: Optional[int], kind: str, data: Any) -> None:
        assert table in ("market_snapshots", "state_snapshots")
        col = "source" if table == "market_snapshots" else "kind"
        self.conn.execute(f"INSERT INTO {table}(tick,{col},data,fetched_at) VALUES(?,?,?,?)",
                          (tick, kind, _j(data), time.time()))

    def latest_snapshot(self, table: str, kind: str) -> Optional[dict]:
        assert table in ("market_snapshots", "state_snapshots")
        col = "source" if table == "market_snapshots" else "kind"
        r = self.conn.execute(f"SELECT tick, data, fetched_at FROM {table} WHERE {col}=? ORDER BY id DESC LIMIT 1",
                              (kind,)).fetchone()
        return {"tick": r["tick"], "data": json.loads(r["data"]), "fetched_at": r["fetched_at"]} if r else None

    # ------------------------------------------------------------- queries
    def latest_pulse(self) -> Optional[dict]:
        r = self.conn.execute("SELECT p.data, p.tick FROM packets p JOIN cursor c ON p.stream_epoch=c.stream_epoch "
                              "WHERE p.kind='telemetry_pulse' ORDER BY p.seq DESC LIMIT 1").fetchone()
        return json.loads(r["data"]) if r else None

    def receipts_since(self, tick: int) -> List[dict]:
        rows = self.conn.execute("SELECT tick, ok, summary, created_id, command_id, data FROM action_receipts "
                                 "WHERE tick >= ? ORDER BY stream_epoch, seq", (tick,)).fetchall()
        return [dict(r) for r in rows]

    def flights(self, assembly_id: Optional[str] = None, limit: int = 20) -> List[dict]:
        q = "SELECT id, tick, assembly_id, phase, outcome, diagnostic FROM flights"
        args: tuple = ()
        if assembly_id:
            q += " WHERE assembly_id=?"
            args = (assembly_id,)
        return [dict(r) for r in self.conn.execute(q + " ORDER BY tick DESC LIMIT ?", args + (limit,)).fetchall()]

    def counts(self) -> dict:
        out = {}
        for t in ("packets", "telemetry_pulses", "action_receipts", "geoscan_cells", "flights", "order_fills", "events",
                  "dms", "gaps", "epochs", "market_snapshots", "outbox"):
            out[t] = self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        return out

    # ------------------------------------------------------------- outbox
    def outbox_get(self, key: str) -> Optional[dict]:
        r = self.conn.execute("SELECT * FROM outbox WHERE idempotency_key=?", (key,)).fetchone()
        return dict(r) if r else None

    def outbox_put(self, key: str, tick: Optional[int], intent: str, actions: list, status: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO outbox(idempotency_key, created_tick, intent, actions, status, created_at) "
                          "VALUES(?,?,?,?,?,?)", (key, tick, intent, _j(actions), status, time.time()))

    def outbox_update(self, key: str, status: str, http_status: Optional[int], response: Any) -> None:
        self.conn.execute("UPDATE outbox SET status=?, http_status=?, response=?, sent_at=? WHERE idempotency_key=?",
                          (status, http_status, _j(response), time.time(), key))
