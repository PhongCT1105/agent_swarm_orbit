import threading
import unittest

from groundseg.agent import fleet


class FakeOrg:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []

    def execute(self, cycle_id, dept, actions, rationale, tick):
        self.calls.append((dept, actions))
        return {"status": "dry_run"}


class FakeRunner:
    def __init__(self, cost):
        self.org = FakeOrg()
        self.cost = cost

        class S:
            def tick(self_inner):
                return 100
        self.state = S()

    def estimate_cost(self, actions):
        return self.cost


class FleetActTest(unittest.TestCase):
    def test_refuses_action_outside_role(self):
        r = FakeRunner(0)
        out = fleet.act(r, "ops", [{"kind": "spot_trade"}], "x", False)
        self.assertEqual(out["status"], "refused")
        self.assertEqual(r.org.calls, [])

    def test_holds_big_spend_until_approved(self):
        r = FakeRunner(200_000)
        acts = [{"kind": "build_assembly", "blueprint_id": "bp"}]
        self.assertEqual(fleet.act(r, "launch", acts, "x", False)["status"], "held")
        self.assertEqual(r.org.calls, [])
        self.assertEqual(fleet.act(r, "launch", acts, "x", True)["status"], "dry_run")
        self.assertEqual(r.org.calls[0][0], "launch")

    def test_routes_to_owning_department(self):
        r = FakeRunner(1000)
        fleet.act(r, "treasury", [{"kind": "post_market_order"}], "x", False)
        self.assertEqual(r.org.calls[0][0], "treasury")

    def test_empty_actions_refused(self):
        self.assertEqual(fleet.act(FakeRunner(0), "ops", [], "x", False)["status"], "refused")

    def test_every_role_has_tools_and_owned_actions(self):
        for role in fleet.ROLES:
            self.assertTrue(fleet.role_tools(role))
        for role in ("ops", "launch", "treasury"):
            self.assertTrue(fleet.owned(role))
