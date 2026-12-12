import json, sqlite3, unittest
from unittest.mock import patch
from .__main__ import ROOT, read, update, demo, collect
from .agents import report, simulate, risk_agent


class Tests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads((ROOT / "plans.json").read_text())
        self.cfg["runs"] = 30
        self.s = demo()

    def test_no_spending(self):
        for route in [
            "/v1/company/actions",
            "/v1/company/state",
            "/v1/company/telemetry",
            "/v1/company/test-stand/flight",
            "https://example.org",
        ]:
            with self.assertRaises(ValueError):
                read(route, "fake")

    @patch("intelligence.__main__.build_opener")
    def test_five_get_requests(self, opener):
        from io import BytesIO

        seen = []

        def respond(req, timeout):
            self.assertEqual(req.get_method(), "GET")
            self.assertIsNone(req.data)
            seen.append(req.full_url.split(".com")[1])
            return BytesIO(
                json.dumps(
                    dict(
                        tick=1,
                        company_id="me",
                        name="Test",
                        cash_usd=1,
                        net_economic_value=1,
                        beamed_power_revenue_usd=0,
                        macro_economy=dict(sectors={}),
                        leaderboard=[],
                        listings=[],
                        packets=[],
                        stream_epoch=0,
                        current_tick=1,
                        has_more=False,
                    )
                ).encode()
            )

        opener.return_value.open.side_effect = respond
        self.assertIsNone(collect("test")["rank"])
        self.assertCountEqual(
            seen,
            [
                "/v1/company/whoami",
                "/v1/market/macro",
                "/v1/leaderboard",
                "/v1/p2p/listings",
                "/v1/company/stream?after_seq=0&limit=1000",
            ],
        )

    def test_history(self):
        db = sqlite3.connect(":memory:")
        for _ in range(2):
            update(db, self.s, self.cfg)
        s = demo()
        s["tick"] += 1
        s["markets"]["beamed_energy"]["clearing_price_usd"] -= 5
        out = update(db, s, self.cfg)
        self.assertEqual(len(out["history"]), 2)
        self.assertAlmostEqual(out["markets"][0]["error"], 5)
        self.assertEqual(
            len(update(db, s | dict(account="other"), self.cfg)["history"]), 1
        )

    def test_hold(self):
        out = report([self.s], self.cfg)
        self.assertEqual(out["pick"], "Hold cash")
        self.assertEqual(out["plans"][1]["cost"], 688742)
        self.assertEqual(out["plans"][3]["status"], "Missing inputs")
        self.assertEqual(out["plans"][0]["status"], "No demand estimate")

    def test_service(self):
        p = self.cfg["plans"][0] | dict(output=0.25, build=3000, maintenance=100)
        self.assertEqual(simulate(p, None, 5, (0, 1, 1)), (1500, 5000, 4))

    def test_manufacturing(self):
        p = self.cfg["plans"][3] | dict(
            build=100,
            transport=200,
            output=0.1,
            wear=0.001,
            delay=1,
            maintenance=1,
            failure=0,
            base_price=10000,
        )
        self.cfg["plans"] = [p]
        self.cfg["end_tick"] = self.s["tick"] + 2
        row = report([self.s], self.cfg)["plans"][0]
        self.assertTrue(0 < row["gross"] < 1000)
        self.assertEqual(row["status"], "Verify assumptions")

    def test_reserve(self):
        row = dict(
            status="Modeled", cost=900, name="Test", net=300, tail=100, verified=True
        )
        self.assertEqual(risk_agent([row.copy()], 1000, 101), "Hold cash")
        self.assertEqual(risk_agent([row.copy()], 1000, 100), "Test")

    def test_failure(self):
        p = self.cfg["plans"][2] | dict(failure=1)
        self.assertEqual(simulate(p, {}, 500, (0, 1, 0.4)), (-176220, 0, None))

    def test_end(self):
        with self.assertRaises(ValueError):
            report([self.s], self.cfg | dict(end_tick=self.s["tick"]))
