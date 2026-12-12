"""Pending deploy/bind/policy handoffs rebuilt from receipts, flights and the outbox (offline)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from groundseg.db import Store
from groundseg.agent.handoff import Handoff, handoff_text, handoff_tools
from groundseg.agent.tools import ToolSpec

FIXTURES = Path(__file__).parent / "fixtures"


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "t.sqlite3")
        self.seq = 0

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def rc(self, tick, summary, created_id=None, ok=1):
        self.seq += 1
        self.store.conn.execute("INSERT INTO action_receipts VALUES(?,?,?,?,?,?,?,?)",
                                (1, self.seq, tick, ok, summary, created_id, None, "{}"))

    def launch(self, tick, asm, kits, status="queued", dest="leo_return"):
        acts = [{"kind": "launch_transit", "assembly_id": asm, "destination_node": dest, "kits": kits,
                 "launch_azimuth_deg": 51.8}]
        self.store.outbox_put(f"k{tick}{asm}", tick, "launch", acts, status)

    def flight(self, fid, tick, asm, to="leo_return"):
        self.store.conn.execute("INSERT INTO flights(id, tick, assembly_id, phase, outcome, to_node, data) "
                                "VALUES(?,?,?,?,?,?,?)", (fid, tick, asm, "ascent", "success", to, "{}"))

    def scenario(self):
        self.rc(2982, "compiled & uploaded Edge Site Autonomy 'zgfab-fdir-v1' (edge-39204)", "edge-39204")
        self.rc(3320, "compiled & uploaded Edge Site Autonomy 'fdir-v2' (edge-39720)", "edge-39720")
        self.rc(3320, "packed payload kit 'zgfab-1' (kit-39719, blueprint ZG-Fab-1, 9.1t) at earth_wallops for $99000",
                "kit-39719")
        self.launch(3407, "asm_starter_lifter_1", ["kit-39719"])
        self.flight("flt-39904", 3409, "asm_starter_lifter_1")
        self.rc(3409, "ORBIT ACHIEVED (flt-39904): Orbit achieved at T+537.0s | payload 9.1t", "trn-39905")

    def test_kit_in_orbit_needs_deploy_by_launch(self):
        self.scenario()
        items = Handoff(self.store).pending()
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual((it["type"], it["kit_id"], it["assembly_id"], it["node"]),
                         ("deploy_kit", "kit-39719", "asm_starter_lifter_1", "leo_return"))
        self.assertEqual(it["steps"][0]["owner"], "launch")
        self.assertEqual(it["steps"][0]["action"], {"kind": "deploy_kit", "kit_id": "kit-39719", "label": "zgfab-1"})
        self.assertEqual([s["action"]["kind"] for s in it["followups"]], ["bind_site_autonomy", "set_policy"])
        self.assertEqual(it["followups"][0]["action"]["program_id"], "edge-39720")
        text = handoff_text(Handoff(self.store))
        self.assertTrue(text.startswith("HANDOFFS PENDING:"))
        self.assertIn("kit-39719", text)
        self.assertLess(len(text), 600)

    def test_deployed_asset_needs_bind_then_policy_by_ops(self):
        self.scenario()
        self.rc(3431, "deployed kit kit-39719 as 'zgfab-1' (asm-39928) at leo_return", "asm-39928")
        items = Handoff(self.store).pending()
        self.assertEqual(len(items), 1)
        steps = items[0]["steps"]
        self.assertEqual([(s["owner"], s["action"]) for s in steps], [
            ("ops", {"kind": "bind_site_autonomy", "assembly_id": "asm-39928", "program_id": "edge-39720"}),
            ("ops", {"kind": "set_policy", "assembly_id": "asm-39928", "duty_cycle": 1.0}),
        ])
        # replaying to before the deploy shows the kit handoff instead
        self.assertEqual(Handoff(self.store, as_of_tick=3420).pending()[0]["type"], "deploy_kit")

    def test_bound_asset_clears_and_empty_text(self):
        self.scenario()
        self.rc(3431, "deployed kit kit-39719 as 'zgfab-1' (asm-39928) at leo_return", "asm-39928")
        self.rc(3433, "bound Edge Site Autonomy 'fdir-v2' (edge-39720) to asm-39928 (0-lag local control active)")
        h = Handoff(self.store)
        self.assertEqual(h.pending(), [])
        self.assertEqual(handoff_text(h), "")

    def test_unqueued_launch_and_failed_receipts_ignored(self):
        self.rc(100, "packed payload kit 'a' (kit-1, blueprint X, 1t) at earth_wallops for $1", "kit-1")
        self.launch(105, "asm-9", ["kit-1"], status="rejected")
        self.flight("flt-1", 106, "asm-9")
        self.rc(106, "ORBIT ACHIEVED (flt-1): ok", "trn-1")
        self.rc(107, "deployed kit kit-2 as 'b' (asm-10) at leo_return", "asm-10", ok=0)
        self.assertEqual(Handoff(self.store).pending(), [])

    def test_arrived_receipt_and_missing_program(self):
        self.rc(100, "packed payload kit 'a' (kit-1, blueprint X, 1t) at earth_wallops for $1", "kit-1")
        self.launch(105, "asm-9", ["kit-1"], dest="meo_ring")
        self.rc(140, "asm-9 arrived at meo_ring")
        items = Handoff(self.store).pending()
        self.assertEqual((items[0]["assembly_id"], items[0]["node"]), ("asm-9", "meo_ring"))
        self.assertIsNone(items[0]["followups"][0]["action"])
        self.assertEqual(items[0]["followups"][0]["owner"], "engineering")

    def test_field_names_match_schema(self):
        self.scenario()
        self.rc(3431, "deployed kit kit-39719 as 'zgfab-1' (asm-39928) at leo_return", "asm-39928")
        self.rc(3409, "x")
        schema = {a["kind"]: a for a in json.loads((FIXTURES / "schema_v18.json").read_text())["actions"]}
        acts = []
        for h in (Handoff(self.store), Handoff(self.store, as_of_tick=3420)):
            for it in h.pending():
                acts += [s["action"] for s in it["steps"] + it["followups"] if s.get("action")]
        self.assertEqual({a["kind"] for a in acts}, {"deploy_kit", "bind_site_autonomy", "set_policy"})
        for a in acts:
            spec = schema[a["kind"]]
            self.assertTrue(set(spec["required"]) <= set(a), a)
            self.assertTrue(set(a) - {"kind"} <= set(spec["fields"]), a)

    def test_tool_never_raises(self):
        self.scenario()
        tools = handoff_tools(Handoff(self.store))
        self.assertEqual([t.name for t in tools], ["pending_handoffs"])
        self.assertIsInstance(tools[0], ToolSpec)
        out = tools[0].handler({})
        self.assertEqual(out["count"], 1)
        self.assertIn("kit-39719", out["text"])

        class Broken:
            @property
            def store(self):
                raise RuntimeError("db gone")
        bad = handoff_tools(Handoff(Broken()))[0].handler({})
        self.assertIn("error", bad)
        self.assertEqual(handoff_text(Handoff(Broken())), "")


if __name__ == "__main__":
    unittest.main()
