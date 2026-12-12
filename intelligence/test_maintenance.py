import json, unittest
from .__main__ import ROOT
from .maintenance import observe, maintenance, compare, policy


class FleetTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "maintenance.json").read_text())
        self.page = dict(company_id="mock", current_tick=15, has_more=False, packets=[])
        for i in range(10, 16):
            unit = dict(
                assembly_id="a", node_id="leo", label="ff-a", health=1 - 0.02 * (i - 10)
            )
            self.page["packets"].append(
                dict(
                    seq=i,
                    tick=i,
                    kind="telemetry_pulse",
                    data=dict(assemblies=[unit], beamed_power_revenue_usd=i * 10),
                )
            )

    def add(self, text):
        self.page["packets"].append(
            dict(
                tick=14,
                seq=len(self.page["packets"]) + 30,
                kind="action_receipt",
                data=dict(summary=text),
            )
        )

    def result(self):
        s = dict(
            tick=15,
            account="mock",
            nev=100,
            leaders=[dict(id=str(i), nev=200) for i in range(10)],
            window=observe(self.page, "mock"),
        )
        return maintenance([s, s], self.cfg, 115)

    def test_shortage(self):
        self.add(
            "off-Earth robotic repair at 'leo' requires 0.78t structural_parts (have 26.55t) + 0.15t avionics (have 0.01t)"
        )
        r = self.result()
        self.assertEqual(r["stocks"][0]["avionics"]["runway"], 0)
        self.assertTrue(any("avionics" in a for a in r["alerts"]))
        self.assertAlmostEqual(r["units"][0]["wear"], 0.02)

    def test_power_and_damage(self):
        self.add(
            "off-Earth robotic repair at 'leo' requires 15.0 kWh power (have 0.0 kWh battery + 0.0 kWh grid)"
        )
        self.add(
            "a suffered catastrophic structural failure (health <= 5%) and cannot be field-repaired"
        )
        r = self.result()
        self.assertEqual(len(r["alerts"]), 2)
        self.assertEqual(r["units"][0]["model"]["action"], "No field repair")

    def test_dedup(self):
        self.add("robotic repair restored a to 100% (+22%, 13.1 kWh, 0.68t parts)")
        r = self.result()
        self.assertAlmostEqual(r["observed"], 0.68 / 5)
        self.assertIsNone(r["stocks"][0]["parts"]["runway"])
        self.assertEqual(r["income"], 10)

    def test_gap(self):
        del self.page["packets"][3]
        r = self.result()
        self.assertEqual(r["span"], 1)
        self.assertIsNone(r["units"][0]["wear"])

    def test_rank(self):
        r = self.result()
        self.assertEqual(r["minimum_top10"], 1)
        self.assertEqual(r["ranks"][1]["rank"], 11)

    def test_replacement(self):
        cfg = self.cfg | dict(
            replacement_delivered=0,
            replacement_delay=0,
            parts_delivered=0,
            avionics_delivered=0,
        )
        self.assertEqual(compare(0.1, 0.02, 50, cfg)["action"], "Replace")
        self.assertEqual(
            compare(0.9, 0.02, 50, cfg | dict(replacement_delivered=999999))["action"],
            "Repair",
        )
        self.assertEqual(compare(0, 0.02, 50, cfg)["action"], "No field repair")
        self.assertAlmostEqual(policy(0.5, 0.02, 0.9, 1, cfg)["parts"], 0.78)

    def test_identity(self):
        with self.assertRaises(ValueError):
            observe(self.page, "other")

    def test_low_manual_stock(self):
        self.cfg["stock"] = {"leo": dict(tick=15, parts=50, avionics=0.05)}
        self.assertTrue(any("before resupply" in a for a in self.result()["alerts"]))
