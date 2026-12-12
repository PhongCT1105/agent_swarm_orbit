"""Persistent agent memory: lessons, decisions, spend, LLM usage, watches, cycle reports,
plus organization-layer state (department proposals, budgets, LLM attribution, memo board).

All tables live in the ground-segment SQLite store and are prefixed ``agent_``.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from groundseg.db import Store

SEED_LESSONS: list[tuple[str, str]] = [
    ("SunSat-1 at sso_polar wore ~2.5% health/tick at any duty cycle and burned out (>395 K) after ~36 ticks; "
     "3 units cost $796k and earned $43k.",
     "receipts/telemetry ticks 1086-1139"),
    ("sso_polar shows 100% collision risk and >100 t debris; unpowered hulls there get hit repeatedly.",
     "catalog nodes + impact events ticks 816-1100"),
    ("Off-Earth repair needs a co-located Fabricator, ShipyardCore or FrameMobile; one robotic repair restored "
     "three SunSats at leo_freeflyer to 100% using 0.42 t structural_parts each.",
     "receipts ticks 1119, 1398"),
    ("Orbital compute is oversupplied (>250% of demand capacity); beamed energy was ~14% saturated at tick 1164.",
     "market macro tick 1164"),
    ("Vacuum-only blueprints (SunSat-2/3/6) cannot be launched from Earth; they need an orbital shipyard with "
     "local BOM.",
     "receipt tick 1076"),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    created_tick INTEGER,
    created_at REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS agent_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id TEXT NOT NULL,
    tick INTEGER,
    actions TEXT NOT NULL,
    verdict TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    expected_value REAL,
    confidence REAL,
    idempotency_key TEXT,
    status TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_spend (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tick INTEGER,
    amount REAL NOT NULL,
    source TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_spend_ts ON agent_spend(ts);
CREATE TABLE IF NOT EXISTS agent_llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    condition TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_tick INTEGER,
    created_at REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    closed_at REAL
);
CREATE TABLE IF NOT EXISTS agent_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id TEXT NOT NULL,
    tick INTEGER,
    trigger TEXT NOT NULL,
    report TEXT NOT NULL,
    cost_usd REAL NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id TEXT NOT NULL,
    department TEXT NOT NULL,
    title TEXT NOT NULL,
    actions TEXT NOT NULL,
    est_cost REAL NOT NULL,
    expected_value REAL,
    confidence REAL,
    rationale TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed',
    status_note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_proposals_cycle ON agent_proposals(cycle_id);
CREATE TABLE IF NOT EXISTS agent_department_budgets (
    department TEXT PRIMARY KEY,
    amount REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_budget_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    department TEXT NOT NULL,
    amount REAL NOT NULL,
    previous REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_department_llm (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    department TEXT NOT NULL,
    cost_usd REAL NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_dept TEXT NOT NULL,
    to_dept TEXT NOT NULL,
    body TEXT NOT NULL,
    cycle_id TEXT,
    created_at REAL NOT NULL
);
"""


@dataclass
class Lesson:
    id: int
    text: str
    evidence: str
    created_tick: int | None


def _j(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), default=str)


class AgentMemory:
    def __init__(self, store: Store):
        self.store = store
        self.conn = store.conn
        self.conn.executescript(SCHEMA)

    # ------------------------------------------------------------- lessons
    def seed_default_lessons(self) -> int:
        n = self.conn.execute("SELECT COUNT(*) AS n FROM agent_lessons").fetchone()["n"]
        if n:
            return 0
        for text, evidence in SEED_LESSONS:
            self.add_lesson(text, evidence)
        return len(SEED_LESSONS)

    def add_lesson(self, text: str, evidence: str, tick: int | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO agent_lessons(text, evidence, created_tick, created_at, active) VALUES(?,?,?,?,1)",
            (text, evidence, tick, time.time()))
        return int(cur.lastrowid)

    def retire_lesson(self, lesson_id: int) -> bool:
        cur = self.conn.execute("UPDATE agent_lessons SET active=0 WHERE id=? AND active=1", (lesson_id,))
        return cur.rowcount > 0

    def lessons(self) -> list[Lesson]:
        rows = self.conn.execute(
            "SELECT id, text, evidence, created_tick FROM agent_lessons WHERE active=1 ORDER BY id ASC").fetchall()
        return [Lesson(r["id"], r["text"], r["evidence"], r["created_tick"]) for r in rows]

    # ----------------------------------------------------------- decisions
    def record_decision(self, cycle_id: str, tick: int | None, actions: list[dict], verdict: dict, rationale: str,
                        expected_value: float | None, confidence: float | None,
                        idempotency_key: str | None, status: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO agent_decisions(cycle_id, tick, actions, verdict, rationale, expected_value, confidence, "
            "idempotency_key, status, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (cycle_id, tick, _j(actions), _j(verdict), rationale, expected_value, confidence,
             idempotency_key, status, time.time()))
        return int(cur.lastrowid)

    def recent_decisions(self, limit: int = 10) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM agent_decisions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["actions"] = json.loads(d["actions"])
            d["verdict"] = json.loads(d["verdict"])
            out.append(d)
        return out

    # --------------------------------------------------------------- spend
    def record_spend(self, tick: int | None, amount: float, source: str, now: float | None = None) -> None:
        self.conn.execute("INSERT INTO agent_spend(tick, amount, source, ts) VALUES(?,?,?,?)",
                          (tick, float(amount), source, time.time() if now is None else now))

    def spent_since(self, since_ts: float) -> float:
        r = self.conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM agent_spend WHERE ts >= ?",
                              (since_ts,)).fetchone()
        return float(r["s"])

    def spent_in_window(self, tick: int | None, window_ticks: int, window_s: float) -> float:
        """Spend in the last `window_ticks` game ticks (rows without a tick fall back to wall-clock time)."""
        if tick is None:
            return self.spent_since(time.time() - window_s)
        r = self.conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM agent_spend WHERE (tick IS NOT NULL AND tick >= ?) "
                              "OR (tick IS NULL AND ts >= ?)", (tick - window_ticks, time.time() - window_s)).fetchone()
        return float(r["s"])

    def total_spent(self, source_prefix: str = "") -> float:
        r = self.conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM agent_spend WHERE substr(source, 1, ?) = ?",
                              (len(source_prefix), source_prefix)).fetchone()
        return float(r["s"])

    # ----------------------------------------------------------- LLM usage
    def record_llm_usage(self, cycle_id: str, model: str, input_tokens: int, output_tokens: int,
                         cache_read_tokens: int, cache_write_tokens: int, cost_usd: float) -> None:
        self.conn.execute(
            "INSERT INTO agent_llm_usage(cycle_id, model, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_tokens, cost_usd, ts) VALUES(?,?,?,?,?,?,?,?)",
            (cycle_id, model, int(input_tokens), int(output_tokens), int(cache_read_tokens),
             int(cache_write_tokens), float(cost_usd), time.time()))

    def llm_spend_total(self) -> float:
        r = self.conn.execute("SELECT COALESCE(SUM(cost_usd), 0) AS s FROM agent_llm_usage").fetchone()
        return float(r["s"])

    # ------------------------------------------------------------- watches
    def add_watch(self, condition: str, note: str, tick: int | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO agent_watches(condition, note, created_tick, created_at, active) VALUES(?,?,?,?,1)",
            (condition, note, tick, time.time()))
        return int(cur.lastrowid)

    def watches(self, active_only: bool = True) -> list[dict]:
        sql = "SELECT * FROM agent_watches" + (" WHERE active=1" if active_only else "") + " ORDER BY id ASC"
        return [dict(r) for r in self.conn.execute(sql).fetchall()]

    def close_watch(self, watch_id: int) -> None:
        self.conn.execute("UPDATE agent_watches SET active=0, closed_at=? WHERE id=? AND active=1",
                          (time.time(), watch_id))

    # ------------------------------------------------------- cycle reports
    def record_cycle_report(self, cycle_id: str, tick: int | None, trigger: str, report: str, cost_usd: float) -> None:
        self.conn.execute(
            "INSERT INTO agent_cycles(cycle_id, tick, trigger, report, cost_usd, created_at) VALUES(?,?,?,?,?,?)",
            (cycle_id, tick, trigger, report, float(cost_usd), time.time()))

    def cycle_reports(self, limit: int = 5) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM agent_cycles ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ======================================================= organization
    # ----------------------------------------------------------- proposals
    def record_proposal(self, cycle_id: str, department: str, title: str, actions: list[dict], est_cost: float,
                        expected_value: float | None, confidence: float | None, rationale: str,
                        evidence: str) -> int:
        now = time.time()
        cur = self.conn.execute(
            "INSERT INTO agent_proposals(cycle_id, department, title, actions, est_cost, expected_value, confidence, "
            "rationale, evidence, status, status_note, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'proposed','',?,?)",
            (cycle_id, department, title, _j(actions), float(est_cost), expected_value, confidence,
             rationale, evidence, now, now))
        return int(cur.lastrowid)

    def proposals(self, cycle_id: str | None = None, status: str | None = None, limit: int = 50) -> list[dict]:
        where, args = [], []
        if cycle_id is not None:
            where.append("cycle_id=?")
            args.append(cycle_id)
        if status is not None:
            where.append("status=?")
            args.append(status)
        sql = "SELECT * FROM agent_proposals"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        out = []
        for r in self.conn.execute(sql, args).fetchall():
            d = dict(r)
            d["actions"] = json.loads(d["actions"])
            out.append(d)
        return out

    def set_proposal_status(self, proposal_id: int, status: str, note: str = "") -> None:
        self.conn.execute("UPDATE agent_proposals SET status=?, status_note=?, updated_at=? WHERE id=?",
                          (status, note, time.time(), proposal_id))

    # ------------------------------------------------------------- budgets
    def department_budget(self, department: str) -> float:
        r = self.conn.execute("SELECT amount FROM agent_department_budgets WHERE department=?",
                              (department,)).fetchone()
        return float(r["amount"]) if r else 0.0

    def set_department_budget(self, department: str, amount: float, reason: str) -> None:
        now = time.time()
        previous = self.department_budget(department)
        self.conn.execute(
            "INSERT INTO agent_department_budgets(department, amount, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(department) DO UPDATE SET amount=excluded.amount, updated_at=excluded.updated_at",
            (department, float(amount), now))
        self.conn.execute(
            "INSERT INTO agent_budget_history(department, amount, previous, reason, ts) VALUES(?,?,?,?,?)",
            (department, float(amount), previous, reason, now))

    def budget_history(self, department: str | None = None, limit: int = 20) -> list[dict]:
        if department is None:
            rows = self.conn.execute("SELECT * FROM agent_budget_history ORDER BY id DESC LIMIT ?",
                                     (limit,)).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM agent_budget_history WHERE department=? ORDER BY id DESC LIMIT ?",
                (department, limit)).fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------- department LLM spend
    def record_department_llm(self, department: str, cost_usd: float) -> None:
        self.conn.execute("INSERT INTO agent_department_llm(department, cost_usd, ts) VALUES(?,?,?)",
                          (department, float(cost_usd), time.time()))

    def department_llm_spend(self, department: str | None = None) -> float:
        if department is None:
            r = self.conn.execute("SELECT COALESCE(SUM(cost_usd), 0) AS s FROM agent_department_llm").fetchone()
        else:
            r = self.conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) AS s FROM agent_department_llm WHERE department=?",
                (department,)).fetchone()
        return float(r["s"])

    # ---------------------------------------------------------- memo board
    def post_message(self, from_dept: str, to_dept: str, body: str, cycle_id: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO agent_messages(from_dept, to_dept, body, cycle_id, created_at) VALUES(?,?,?,?,?)",
            (from_dept, to_dept, body, cycle_id, time.time()))
        return int(cur.lastrowid)

    def messages_for(self, dept: str, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM agent_messages WHERE to_dept=? OR to_dept='all' ORDER BY id DESC LIMIT ?",
            (dept, limit)).fetchall()
        return [dict(r) for r in rows]
