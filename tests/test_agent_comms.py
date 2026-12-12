"""BizDev comms desk: synthetic DMs/RFPs/listings in a temp Store, no network."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from groundseg.db import Store
from groundseg.agent.comms import CommsDesk, comms_text, comms_tools, listing_terms, parse_offer
from groundseg.agent.state import GameState
from groundseg.agent.tools import ToolSpec

US = "co-1"
SCHEMA = json.loads((Path(__file__).parent / "fixtures" / "schema_v18.json").read_text())
ACTIONS = {a["kind"]: a for a in SCHEMA["actions"]}


class FakeClient:
    def __getattr__(self, name):
        raise AssertionError(f"comms must not call the client ({name})")


class CommsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "gs.sqlite3")
        self.state = GameState(self.store, FakeClient())
        self.desk = CommsDesk(self.store, self.state)
        self.store.reset_cursor(1, 0)
        self.pulse(100)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def pulse(self, tick):
        self.store.conn.execute(
            "INSERT INTO packets(stream_epoch, seq, tick, kind, data, received_at) VALUES(?,?,?,?,?,?)",
            (1, tick, tick, "telemetry_pulse", json.dumps({"tick": tick, "cash": 1e6}), time.time()))

    def dm(self, mid, tick, sender, topic, body):
        d = {"id": mid, "tick": tick, "sender_id": sender, "recipient_id": US, "topic": topic, "body": body}
        self.store.conn.execute("INSERT INTO dms VALUES(?,?,?,?,?,?)", (mid, tick, sender, topic, body, json.dumps(d)))

    def assert_valid(self, action):
        spec = ACTIONS[action["kind"]]
        for f in spec["required"]:
            self.assertIn(f, action, f"{action['kind']} missing {f}")
        self.assertTrue(set(action) <= set(spec["fields"]) | {"kind"}, action)

    # ------------------------------------------------------------ tests
    def test_parse_offer(self):
        o = parse_offer("Selling 8 t of refined_rare at $12,500/t, see lst-42 and gnc-7")
        self.assertEqual(o["price"], 12500.0)
        self.assertEqual(o["tonnes"], 8.0)
        self.assertEqual(o["commodity"], "refined_rare")
        self.assertIn("lst-42", o["refs"])
        self.assertEqual(parse_offer("licence for $10k")["price"], 10000.0)
        self.assertEqual(parse_offer("ascent_license $10,000/license")["service"], "software_license")
        self.assertEqual(parse_offer("")["price"], None)

    def test_inbox_and_answered(self):
        self.dm("msg-1", 90, "co-2", "ascent_license", "Starter GNC gnc-5 for $10,000/license")
        self.dm("msg-2", 95, "co-3", "water", "We sell 20 tonnes water_ice at $800")
        rows = self.desk.inbox()
        self.assertEqual([r["id"] for r in rows], ["msg-2", "msg-1"])
        self.assertEqual(rows[0]["from"], "co-3")
        self.assertEqual(rows[0]["offer"]["commodity"], "water_ice")
        self.assertEqual(rows[0]["offer"]["tonnes"], 20.0)
        self.assertFalse(rows[0]["answered"])
        self.store.outbox_put("k1", 96, "reply", [{"kind": "send_comms", "recipient_id": "co-3", "topic": "re: water",
                                                   "body": "ok"}], "queued")
        self.store.outbox_put("k2", 97, "reply", [{"kind": "send_comms", "recipient_id": "co-2", "topic": "x",
                                                   "body": "y"}], "rejected")
        un = self.desk.inbox(unanswered_only=True)
        self.assertEqual([r["id"] for r in un], ["msg-1"])
        self.assertEqual(len(self.desk.inbox(limit=1)), 1)

    def test_opportunities_actions_match_schema(self):
        self.dm("msg-1", 90, "co-2", "ascent_license", "Starter GNC gnc-5 for $10,000/license")
        self.store.snapshot("market_snapshots", 100, "rfps", {"rfps": [
            {"id": "open_rfp", "kind": "commodity_delivery", "bid_deadline_tick": 150, "deadline_tick": 400,
             "payout": 500000.0, "bid_count": 1, "my_bid": None},
            {"id": "closed_rfp", "kind": "comms_coverage", "bid_deadline_tick": 50, "payout": 900000.0},
            {"id": "bid_rfp", "kind": "comms_coverage", "bid_deadline_tick": 300, "payout": 900000.0,
             "my_bid": {"ask_payout": 1}}]})
        self.store.snapshot("market_snapshots", 100, "listings", {"listings": [
            {"id": "lst-1", "company_id": "co-4", "service_kind": "software_license", "node_id": "earth_sonora",
             "unit_price": 150000.0, "capacity": 20.0, "description": "ascent_v1 (gnc-99): proven"},
            {"id": "lst-2", "company_id": "co-4", "service_kind": "launch_rideshare", "node_id": "earth_mojave",
             "unit_price": 4500.0, "capacity": 4.0, "description": "pad"},
            {"id": "lst-3", "company_id": US, "service_kind": "launch_rideshare", "node_id": "earth_wallops",
             "unit_price": 2000.0, "capacity": 4.0, "description": "ours"}]})
        ideas = self.desk.opportunities()
        refs = [i["ref"] for i in ideas]
        self.assertEqual(ideas[0]["source"], "dm")
        self.assertEqual(ideas[0]["action"]["kind"], "send_comms")
        self.assertEqual(ideas[0]["action"]["recipient_id"], "co-2")
        self.assertIn("open_rfp", refs)
        self.assertNotIn("closed_rfp", refs)
        self.assertNotIn("bid_rfp", refs)
        self.assertNotIn("lst-3", refs)   # our own listing
        rfp = next(i for i in ideas if i["ref"] == "open_rfp")
        self.assertEqual(rfp["action"], {"kind": "submit_rfp_bid", "rfp_id": "open_rfp", "ask_payout": 425000.0})
        lic = next(i for i in ideas if i["ref"] == "lst-1")
        self.assertEqual(lic["action"]["kind"], "propose_p2p_contract")
        self.assertEqual(lic["action"]["terms"], {"kind": "software_license", "program_id": "gnc-99"})
        self.assertEqual(lic["action"]["counterparty_id"], "co-4")
        self.assertEqual(next(i for i in ideas if i["ref"] == "lst-2")["action"]["kind"], "send_comms")
        for i in ideas:
            self.assert_valid(i["action"])
        self.assertEqual([i["rank"] for i in ideas], list(range(1, len(ideas) + 1)))

    def test_listing_terms_variants(self):
        variants = set(SCHEMA["types"]["P2pTerms"])
        t = listing_terms({"service_kind": "power_supply", "node_id": "leo_return"})
        self.assertIn(t["kind"], variants)
        self.assertEqual(set(t), set(SCHEMA["types"]["P2pTerms"]["power_sla"]))
        self.assertIsNone(listing_terms({"service_kind": "refining", "node_id": "leo_return"}))

    def test_comms_text(self):
        self.assertEqual(comms_text(self.desk), "")
        for n in range(30):
            self.dm(f"msg-{n}", 90, f"co-{n + 10}", "a very long topic " * 10, "body " * 100)
        t = comms_text(self.desk)
        self.assertTrue(t.startswith("INBOX: 30 unanswered DMs"))
        self.assertLess(len(t), 500)

    def test_tools(self):
        tools = comms_tools(self.desk)
        self.assertEqual([t.name for t in tools], ["read_inbox", "deal_opportunities"])
        for t in tools:
            self.assertIsInstance(t, ToolSpec)
            self.assertFalse(t.input_schema["additionalProperties"])
        self.dm("msg-1", 90, "co-2", "hi", "deal for $5")
        out = tools[0].handler({"unanswered_only": True})
        self.assertEqual(out["count"], 1)
        self.assertIn("error", tools[0].handler("bad"))
        self.assertIn("error", tools[0].handler({"limit": "x"}))
        self.assertEqual(tools[1].handler(None)["count"], 1)
        self.store.conn.execute("DROP TABLE dms")
        self.assertIn("error", tools[1].handler({}))
        self.assertEqual(comms_text(self.desk), "")


if __name__ == "__main__":
    unittest.main()
