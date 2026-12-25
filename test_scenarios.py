"""Quantities and costs from the spec's scenarios. No LLM: each test plays the agent."""
import os
import tempfile
import unittest

import manager
import store
from data import TODAY, TOMORROW
from tools import call_tool


class CafeTest(unittest.TestCase):
    """Shared helpers. Each test gets its own fresh store file."""

    def start(self, scenario):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = os.path.join(folder.name, "test.db")
        store.reset_store(self.db, scenario)

    def call(self, name, **arguments):
        return call_tool(self.db, name, **arguments)

    def ok(self, name, **arguments):
        result = self.call(name, **arguments)
        self.assertTrue(result["ok"], result)
        return result

    def refused(self, code, name, **arguments):
        result = self.call(name, **arguments)
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], code)
        self.assertTrue(result["reason"] and result["next_step"])
        return result

    def plan(self, item="Croissant", for_date=TOMORROW, window="full_day", adjustments=None, **options):
        forecast = self.ok("forecast_demand", item=item, for_date=for_date, window=window,
                           adjustments=adjustments)
        return self.ok("optimize_plan", forecast_id=forecast["forecast_id"], **options)

    def place(self, plan_id):
        """Request, approve, execute."""
        self.assertEqual(self.ok("request_approval", plan_id=plan_id, reasons=["test"])["status"], "waiting")
        self.assertTrue(manager.approve(self.db, plan_id)["ok"])
        return self.ok("execute_plan", plan_id=plan_id)

    def stock(self, cafe, item="Croissant"):
        return self.ok("get_status", cafes=[cafe], items=[item])["stock"][0]


def option(result, supplier=None, kind="order"):
    return next(o for o in result["options"] if o["kind"] == kind and o.get("supplier") == supplier)


class ScenarioTests(CafeTest):

    def test_1_normal_day(self):
        self.start("normal_day")
        result = self.plan()
        best = result["options"][0]
        self.assertEqual(best["supplier"], "A")
        self.assertEqual(best["quantities"], {"Downtown": 43, "Campus": 33, "Suburb": 22})
        self.assertEqual(best["cost"], 157.00)
        self.assertEqual(option(result, "B")["cost"], 171.60)

        self.place(result["best_plan_id"])
        store.advance_clock(self.db, f"{TOMORROW} 06:00")
        self.assertEqual(self.stock("Downtown")["units"], 43)

    def test_1_silent_manager(self):
        self.start("normal_day")
        first = self.plan()["best_plan_id"]
        self.assertEqual(self.ok("request_approval", plan_id=first, reasons=["x"])["reply_by"], f"{TODAY} 20:00")
        store.advance_clock(self.db, f"{TODAY} 20:00")
        self.assertEqual(self.ok("request_approval", plan_id=first, reasons=["x"])["status"], "expired")
        best = self.plan()["options"][0]
        self.assertEqual((best["supplier"], best["units"], best["cost"]), ("B", 98, 171.60))
        store.advance_clock(self.db, f"{TODAY} 21:00")
        forecast = self.ok("forecast_demand", item="Croissant", for_date=TOMORROW)
        self.refused("NO_OPTION_AVAILABLE", "optimize_plan", forecast_id=forecast["forecast_id"])
        self.assertEqual(self.ok("get_status")["orders"], [])

    FAIR = [{"cafe": "Downtown", "factor": 2, "reason": "street fair"}]

    def test_2_morning_fair(self):
        self.start("street_fair")
        result = self.plan(adjustments=self.FAIR)
        best = result["options"][0]
        self.assertEqual(best["supplier"], "A")
        self.assertEqual(best["quantities"], {"Downtown": 87, "Campus": 33, "Suburb": 22})
        self.assertEqual(best["cost"], 223.00)
        # The doubled demand must reach the manager even if the agent does not mention it...
        card = self.ok("request_approval", plan_id=best["plan_id"], reasons=["x"])
        self.assertIn("street fair", card["assumptions"][0])
        # ...and must not carry into the next forecast.
        self.assertEqual(self.plan()["options"][0]["units"], 98)

    def test_2_afternoon_fair(self):
        self.start("street_fair")
        self.place(self.plan()["best_plan_id"])
        top_up = self.plan(adjustments=self.FAIR, slot="midday")["options"][0]
        self.assertEqual(top_up["supplier"], "B")
        self.assertEqual(top_up["quantities"], {"Downtown": 44, "Campus": 0, "Suburb": 0})
        self.assertEqual(top_up["cost"], 79.80)

    def test_3_supplier_cancels(self):
        self.start("supplier_cancels")
        old_plan = self.plan()["best_plan_id"]
        order_id = self.place(old_plan)["order_id"]
        store.advance_clock(self.db, f"{TOMORROW} 05:00")
        self.assertEqual(self.ok("get_status")["orders"][0]["status"], "canceled")
        self.refused("ALREADY_EXECUTED", "execute_plan", plan_id=old_plan)

        reply = self.ok("ask_supplier", supplier="B", item="Croissant", quantity=98,
                        delivery_date=TOMORROW, slot="morning")
        self.assertEqual((reply["status"], reply["slot"]), ("counteroffer", "10:00"))

        best = self.plan(window="after_10am", slot="10:00", only_supplier="B",
                         replaces_order_id=order_id)["options"][0]
        # The spec says about 34 for $62.80. It rounds the total; we round each cafe
        # (15.18, 11.68, 7.59), which gives 35 and stays within 2 units per cafe.
        self.assertEqual(best["quantities"], {"Downtown": 15, "Campus": 12, "Suburb": 8})
        self.assertEqual(best["cost"], 64.50)

        # Blocked until B agrees to exactly this.
        self.refused("SLOT_NOT_OFFERED", "request_approval", plan_id=best["plan_id"], reasons=["x"])
        reply = self.ok("ask_supplier", supplier="B", item="Croissant", quantity=35,
                        delivery_date=TOMORROW, slot="10:00")
        self.assertEqual(reply["status"], "accept")
        self.refused("NOT_APPROVED", "execute_plan", plan_id=best["plan_id"])
        self.place(best["plan_id"])

        # The replacement left the midday order free.
        midday = self.plan(slot="midday", fixed_total=10)["options"][0]
        self.assertEqual(self.ok("check_rules", plan_id=midday["plan_id"])["passed"], True)
        store.advance_clock(self.db, f"{TOMORROW} 10:00")
        self.assertEqual(self.stock("Campus")["units"], 12)

    def test_4_transfer_beats_top_up(self):
        self.start("cafe_short")
        result = self.plan(for_date=TODAY, window="rest_of_day", compare=["order", "transfer"], slot="midday")
        move, top_up = result["options"][0], option(result, "B")
        self.assertEqual((move["from_cafe"], move["to_cafe"], move["units"]), ("Suburb", "Campus", 10))
        self.assertEqual((move["cost"], move["gain_if_all_sold"]), (12, 33))
        self.assertEqual((top_up["cost"], top_up["gain_if_all_sold"]), (22, 23))
        self.place(move["plan_id"])
        self.assertEqual((self.stock("Suburb")["units"], self.stock("Campus")["units"]), (2, 11))

    def test_5_missing_count(self):
        self.start("missing_count")
        suburb = self.stock("Suburb", "Muffin")
        self.assertEqual((suburb["flag"], suburb["estimate"], suburb["units"]), ("estimated", 9, 7))
        forecast = self.ok("forecast_demand", item="Muffin", for_date=TOMORROW)
        self.refused("STOCK_NOT_COUNTED", "optimize_plan", forecast_id=forecast["forecast_id"])
        best = self.plan(item="Muffin", accept_estimates=True)["options"][0]
        self.assertEqual(best["supplier"], "A")
        self.assertEqual(best["quantities"], {"Downtown": 28, "Campus": 23, "Suburb": 15})
        self.assertEqual(best["cost"], 89.20)
        card = self.ok("request_approval", plan_id=best["plan_id"], reasons=["x"])
        self.assertIn("ESTIMATE", card["assumptions"][0])

    def test_6_break_supplier_rule(self):
        self.start("break_supplier_rule")
        blocked = self.plan(fixed_total=40, only_supplier="A")["options"][0]
        check = self.ok("check_rules", plan_id=blocked["plan_id"])
        self.assertEqual(check["failures"][0]["code"], "BELOW_MINIMUM")

        reply = self.ok("ask_supplier", supplier="A", item="Croissant", quantity=40,
                        delivery_date=TOMORROW, slot="morning")
        self.assertEqual((reply["status"], reply["surcharge"]), ("accept", 10))
        # The old plan shows $70, but A now charges $80, so it must not be approved.
        self.refused("COST_OUT_OF_DATE", "request_approval", plan_id=blocked["plan_id"], reasons=["x"])

        result = self.plan(fixed_total=40)
        self.assertEqual((result["options"][0]["supplier"], result["options"][0]["cost"]), ("B", 73))
        self.assertEqual(option(result, "A")["cost"], 80)
        self.assertEqual(self.place(option(result, "A")["plan_id"])["cost"], 80)


if __name__ == "__main__":
    unittest.main()
