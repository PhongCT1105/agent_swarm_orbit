"""Nemo ground-segment bridge: twin payload envelope, receipt history, history import, tool wiring."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from groundseg.agent import nemo_bridge as nb
from groundseg.agent.org import BY_KEY, CEO_READ_TOOLS
from groundseg.db import Store

HAVE_NEMO = (nb.nemo_root() / "ground" / "twin.py").exists()


def _nemo_store(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE packets (epoch TEXT, seq INTEGER, tick INTEGER, kind TEXT, data TEXT, received_at REAL,
                              PRIMARY KEY (epoch, seq));
        CREATE TABLE receipts (epoch TEXT, seq INTEGER, tick INTEGER, ok INTEGER, summary TEXT, created_id TEXT,
                               data TEXT, PRIMARY KEY (epoch, seq));
        CREATE TABLE pulses (tick INTEGER PRIMARY KEY, cash REAL, debt REAL, data TEXT);
        CREATE TABLE actions_sent (id INTEGER PRIMARY KEY, sent_at REAL, tick_hint INTEGER, idempotency_key TEXT,
                                   actions TEXT, response TEXT);
        CREATE TABLE gaps (id INTEGER PRIMARY KEY, epoch TEXT, from_seq INTEGER, to_seq INTEGER,
                           evicted_before_tick INTEGER, noted_at REAL);
    """)
    pulse = {"cash": 1000.0, "credit_debt": 0.0, "assemblies": []}
    receipt = {"ok": True, "summary": "bought 10t lox at earth_reykjavik for $1270 ($127/t)", "tick": 11}
    con.executemany("INSERT INTO packets VALUES (?,?,?,?,?,0)", [
        ("e0", 1, 10, "telemetry_pulse", json.dumps(pulse)),
        ("e0", 2, 11, "action_receipt", json.dumps(receipt)),
        ("e0", 3, 20, "action_receipt", json.dumps({**receipt, "tick": 20})),
    ])
    con.executemany("INSERT INTO receipts VALUES ('e0',?,?,1,?,NULL,'{}')", [
        (2, 11, receipt["summary"]), (3, 20, receipt["summary"])])
    con.execute("INSERT INTO pulses VALUES (10, 1000.0, 0.0, '{}')")
    con.execute("INSERT INTO actions_sent(sent_at, tick_hint) VALUES (0, 18)")   # we sent the tick-20 one
    con.commit()
    con.close()


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = Path(self.tmp.name) / "ground.db"
        _nemo_store(self.src)
        os.environ["NEMO_DB"] = str(self.src)

    def tearDown(self):
        os.environ.pop("NEMO_DB", None)
        self.tmp.cleanup()

    def test_foreign_receipts_and_spend(self):
        h = nb.ground_history()
        self.assertEqual(h["packets"], 3)
        self.assertEqual([r["sent_by_nemo"] for r in h["receipts"]], [False, True])
        self.assertEqual(h["foreign_receipts"], 1)
        self.assertAlmostEqual(h["receipted_spend_usd"], 2540.0)
        self.assertIn("another controller", h["note"])

    def test_import_is_idempotent_and_keeps_cursor(self):
        store = Store(Path(self.tmp.name) / "swarm.sqlite3")
        store.reset_cursor(7, 99)
        first = nb.import_history(store)
        again = nb.import_history(store)
        self.assertEqual((first["packets_read"], first["added"]), (3, 3))
        self.assertEqual(again["added"], 0)
        self.assertEqual(store.cursor(), (7, 99))
        self.assertEqual(len(store.receipts_since(0)), 2)
        # history lands in the derived tables; latest_pulse stays bound to the live cursor epoch
        row = store.conn.execute("SELECT tick, cash FROM telemetry_pulses").fetchone()
        self.assertEqual((row["tick"], row["cash"]), (10, 1000.0))
        self.assertIsNone(store.latest_pulse())

    def test_import_into_empty_store_leaves_no_cursor(self):
        store = Store(Path(self.tmp.name) / "fresh.sqlite3")
        nb.import_history(store)
        self.assertIsNone(store.cursor())

    def test_tool_returns_error_data_when_store_missing(self):
        os.environ["NEMO_DB"] = str(Path(self.tmp.name) / "missing.db")
        tool = {t.name: t for t in nb.nemo_tools()}["nemo_ground_history"]
        self.assertIn("error", tool.handler({}))


class WiringTest(unittest.TestCase):
    def test_departments_can_call_bridge_tools(self):
        for key in ("engineering", "launch", "exploration"):
            self.assertIn("payload_envelope", BY_KEY[key].read_tools)
        self.assertIn("nemo_ground_history", BY_KEY["treasury"].read_tools)
        self.assertIn("payload_envelope", CEO_READ_TOOLS)
        self.assertIn("nemo_ground_history", CEO_READ_TOOLS)

    def test_tool_specs(self):
        names = [t.name for t in nb.nemo_tools()]
        self.assertEqual(names, ["payload_envelope", "nemo_flight_programs", "nemo_ground_history"])


@unittest.skipUnless(HAVE_NEMO, "Nemo ground segment not present next to the repo")
class TwinTest(unittest.TestCase):
    def test_reference_payload_reaches_orbit_and_lands(self):
        r = nb.fly(7.8, recover=True)
        self.assertEqual(r["orbit"], "success")
        self.assertEqual(r["booster"], "landed")
        self.assertGreater(r["s2_dv_left_ms"], 61.2)       # covers the sso_polar plane change

    def test_expending_booster_lifts_more(self):
        rec = nb.max_payload(True, tol_t=0.5)["max_payload_t"]
        exp = nb.max_payload(False, tol_t=0.5)["max_payload_t"]
        self.assertGreater(exp, rec)
        self.assertGreater(rec, 7.8)

    def test_verdict_for_oversized_payload(self):
        out = nb.payload_envelope({"payload_t": 30.0})
        self.assertEqual(out["verdict"], "does not reach orbit on this vehicle")


if __name__ == "__main__":
    unittest.main()
