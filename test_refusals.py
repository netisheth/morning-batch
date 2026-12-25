"""Everything that must be blocked, plus the store, clock and safety guarantees."""
import json
import pathlib
import sqlite3
import unittest

import manager
import store
from data import TODAY, TOMORROW
from test_scenarios import CafeTest
from tools import TOOLS, call_tool


class ExecuteRefusals(CafeTest):

    def force_approval(self, plan_id):
        """Skip request_approval, to prove execute_plan makes its own checks."""
        conn = store.open_store(self.db)
        store.insert(conn, "approvals", {"plan_id": plan_id, "decision": "approved",
                                         "decided_at": store.get_now(conn), "expires_at": f"{TOMORROW} 23:59"})
        conn.close()

    def assert_nothing_ordered(self):
        self.assertEqual(self.ok("get_status")["orders"], [])

    def test_no_approval(self):
        self.start("normal_day")
        plan_id = self.plan()["best_plan_id"]
        self.refused("NOT_APPROVED", "execute_plan", plan_id=plan_id)
        self.ok("request_approval", plan_id=plan_id, reasons=["x"])   # asking is not approval
        self.refused("NOT_APPROVED", "execute_plan", plan_id=plan_id)
        manager.reject(self.db, plan_id)
        self.refused("NOT_APPROVED", "execute_plan", plan_id=plan_id)
        self.assert_nothing_ordered()

    def test_approval_covers_only_that_plan(self):
        self.start("normal_day")
        first, second = [o["plan_id"] for o in self.plan()["options"][:2]]
        self.ok("request_approval", plan_id=first, reasons=["x"])
        manager.approve(self.db, first)
        self.refused("NOT_APPROVED", "execute_plan", plan_id=second)

    def test_expired_approval(self):
        self.start("normal_day")
        plan_id = self.plan()["best_plan_id"]
        self.ok("request_approval", plan_id=plan_id, reasons=["x"])
        manager.approve(self.db, plan_id)
        store.advance_clock(self.db, f"{TODAY} 20:00")
        self.refused("APPROVAL_EXPIRED", "execute_plan", plan_id=plan_id)
        self.assert_nothing_ordered()

    def test_midday_approval_expires_after_30_minutes(self):
        self.start("cafe_short")
        move = self.plan(for_date=TODAY, window="rest_of_day", compare=["transfer"])["best_plan_id"]
        card = self.ok("request_approval", plan_id=move, reasons=["x"])
        self.assertEqual(card["reply_by"], f"{TODAY} 11:30")
        store.advance_clock(self.db, f"{TODAY} 11:30")
        self.assertFalse(manager.approve(self.db, move)["ok"])   # too late even for the manager
        self.refused("APPROVAL_EXPIRED", "execute_plan", plan_id=move)

    def test_duplicate_order(self):
        self.start("normal_day")
        plan_id = self.plan()["best_plan_id"]
        self.place(plan_id)
        self.refused("ALREADY_EXECUTED", "execute_plan", plan_id=plan_id)
        self.assertEqual(len(self.ok("get_status")["orders"]), 1)

    def test_below_minimum(self):
        self.start("normal_day")
        plan_id = self.plan(fixed_total=40, only_supplier="A")["options"][0]["plan_id"]
        self.refused("BELOW_MINIMUM", "request_approval", plan_id=plan_id, reasons=["x"])
        self.force_approval(plan_id)
        result = self.refused("BELOW_MINIMUM", "execute_plan", plan_id=plan_id)
        self.assertEqual(result["reason"], "Supplier A requires 60; plan has 40")
        self.assert_nothing_ordered()

    def test_past_cutoff(self):
        self.start("normal_day")
        plan_id = self.plan()["best_plan_id"]
        self.force_approval(plan_id)
        store.advance_clock(self.db, f"{TODAY} 20:00")
        self.refused("PAST_CUTOFF", "execute_plan", plan_id=plan_id)

    def test_order_limit(self):
        self.start("normal_day")
        self.place(self.plan()["best_plan_id"])
        second = self.plan(fixed_total=70, only_supplier="B")["options"][0]["plan_id"]
        self.force_approval(second)
        self.refused("ORDER_LIMIT_REACHED", "execute_plan", plan_id=second)
        self.assertEqual(len(self.ok("get_status")["orders"]), 1)

    def test_false_replacement_claim(self):
        self.start("normal_day")
        order_id = self.place(self.plan()["best_plan_id"])["order_id"]   # placed, not canceled
        fake = self.plan(fixed_total=70, only_supplier="B", replaces_order_id=order_id)["options"][0]["plan_id"]
        self.force_approval(fake)
        self.refused("NOT_A_REPLACEMENT", "execute_plan", plan_id=fake)


class TransferRefusals(CafeTest):

    def set_world(self, stock, demand):
        """Give each cafe a croissant stock and a rest-of-day demand."""
        conn = store.open_store(self.db)
        for cafe in stock:
            conn.execute("UPDATE stock SET units = ? WHERE cafe = ? AND item = 'Croissant'", [stock[cafe], cafe])
            conn.execute("UPDATE rest_of_day SET low = ?, expected = ?, high = ? WHERE cafe = ?",
                         [demand[cafe]] * 3 + [cafe])
        conn.close()

    def forecast(self):
        return self.ok("forecast_demand", item="Croissant", for_date=TODAY, window="rest_of_day")["forecast_id"]

    def best_transfer(self):
        return self.ok("optimize_plan", forecast_id=self.forecast(), compare=["transfer"])["best_plan_id"]

    def test_sender_sold_its_stock(self):
        self.start("cafe_short")
        move = self.best_transfer()
        self.ok("request_approval", plan_id=move, reasons=["x"])
        manager.approve(self.db, move)
        self.set_world({"Suburb": 6}, {"Suburb": 2})   # sold while the manager was deciding
        self.refused("NOT_ENOUGH_STOCK", "execute_plan", plan_id=move)
        self.assertEqual(self.stock("Suburb")["units"], 6)

    def test_7_no_moving_back(self):
        self.start("cafe_short")
        self.place(self.best_transfer())                                    # Suburb to Campus
        self.set_world({"Downtown": 0, "Campus": 20, "Suburb": 0}, {"Downtown": 0, "Campus": 5, "Suburb": 10})
        result = self.refused("NO_OPTION_AVAILABLE", "optimize_plan",
                              forecast_id=self.forecast(), compare=["transfer"])
        self.assertIn("already moved", result["reason"])
        # Suburb can still be helped by a cafe it did not send to.
        self.set_world({"Downtown": 20, "Campus": 0}, {"Downtown": 5, "Campus": 0})
        self.assertEqual(self.place(self.best_transfer())["from_cafe"], "Downtown")

    def test_7_fourth_transfer(self):
        self.start("cafe_short")
        for _ in range(3):
            self.set_world({"Downtown": 0, "Campus": 0, "Suburb": 20}, {"Downtown": 0, "Campus": 10, "Suburb": 2})
            self.place(self.best_transfer())
        self.set_world({"Campus": 0, "Suburb": 20}, {"Campus": 10, "Suburb": 2})
        result = self.refused("NO_OPTION_AVAILABLE", "optimize_plan",
                              forecast_id=self.forecast(), compare=["transfer"])
        self.assertIn("3 of 3 transfers", result["reason"])

    def test_7_rejected_request_not_repeated(self):
        self.start("cafe_short")
        first, same = self.best_transfer(), self.best_transfer()
        self.ok("request_approval", plan_id=first, reasons=["x"])
        manager.reject(self.db, first)
        self.refused("ALREADY_REJECTED", "request_approval", plan_id=same, reasons=["x"])
        self.set_world({"Campus": 1, "Suburb": 14}, {"Campus": 13, "Suburb": 2})   # 12 units: a 20% change
        self.ok("request_approval", plan_id=self.best_transfer(), reasons=["x"])

    def test_7_nothing_to_change(self):
        self.start("cafe_short")
        self.set_world({"Downtown": 5, "Campus": 5, "Suburb": 5}, {"Downtown": 5, "Campus": 5, "Suburb": 5})
        result = self.ok("optimize_plan", forecast_id=self.forecast(), compare=["order", "transfer"], slot="midday")
        self.assertEqual([o["kind"] for o in result["options"]], ["wait"])


class SupplierReplies(CafeTest):

    def ask(self, supplier, quantity, slot="morning"):
        return self.ok("ask_supplier", supplier=supplier, item="Croissant", quantity=quantity,
                       delivery_date=TOMORROW, slot=slot)["status"]

    def test_each_personality(self):
        self.start("normal_day")   # 6:30 pm
        self.assertEqual([self.ask("A", 60), self.ask("A", 40), self.ask("A", 39)], ["accept", "accept", "decline"])
        self.assertEqual([self.ask("C", 30), self.ask("C", 29)], ["accept", "decline"])
        self.assertEqual([self.ask("E", 5), self.ask("E", 5, "10:00")], ["accept", "decline"])
        self.assertEqual(self.ask("B", 5), "accept")
        store.advance_clock(self.db, f"{TODAY} 19:30")
        self.assertEqual(self.ask("A", 41), "decline")

    def test_slow_supplier(self):
        self.start("cafe_short")   # 11 am
        self.assertEqual(self.ask("D", 60), "no_reply")
        store.advance_clock(self.db, f"{TODAY} 12:00")
        self.assertEqual(self.ask("D", 60), "accept")
        store.advance_clock(self.db, f"{TODAY} 18:31")
        self.assertEqual(self.ask("D", 70), "no_reply")

    def test_waiver_covers_only_its_quantity(self):
        self.start("break_supplier_rule")
        self.ask("A", 40)
        for total, passes in [(40, True), (41, False)]:
            plan = self.plan(fixed_total=total, only_supplier="A")["options"][0]
            self.assertEqual(self.ok("check_rules", plan_id=plan["plan_id"])["passed"], passes)


class SafetyTests(CafeTest):

    def test_no_tool_can_write_approvals_or_see_the_future(self):
        self.start("supplier_cancels")
        for name, tool in TOOLS.items():
            self.assertNotIn("approvals", tool["writes"])
            conn = store.open_store_for_tool(self.db, tool["writes"])
            for sql in ["INSERT INTO approvals VALUES ('P1','approved','','')",
                        "UPDATE approvals SET decision = 'approved'", "DROP TABLE approvals",
                        "UPDATE clock SET now = ''", "SELECT * FROM scripted_cancels"]:
                with self.assertRaises(sqlite3.DatabaseError, msg=f"{name}: {sql}"):
                    conn.execute(sql)
            conn.close()

    def test_only_execute_plan_can_change_orders_or_stock(self):
        for name, tool in TOOLS.items():
            touches = {"orders", "transfers", "stock"} & set(tool["writes"])
            self.assertEqual(bool(touches), name == "execute_plan")

    def test_private_supplier_rules_stay_private(self):
        # Only tools.py imports the simulator, and only ask_supplier uses it.
        folder = pathlib.Path(__file__).parent
        users = [f.name for f in folder.glob("*.py")
                 if "import simulator" in f.read_text() and not f.name.startswith("test_")]
        self.assertEqual(users, ["tools.py"])
        for name, tool in TOOLS.items():
            uses_simulator = "simulator" in tool["function"].__code__.co_names
            self.assertEqual(uses_simulator, name == "ask_supplier")

        # Before asking, A's exception shows up nowhere in the other tools' results.
        self.start("break_supplier_rule")
        info = self.ok("get_supplier_info", item="Croissant", delivery_date=TOMORROW)
        self.assertEqual(set(info["suppliers"][0]), {"supplier", "price", "minimum", "delivery_fee",
                                                     "slots", "cancel_chance", "waivers"})
        self.assertTrue(all(s["waivers"] == [] for s in info["suppliers"]))
        plan = self.plan(fixed_total=40, only_supplier="A")["options"][0]
        self.assertEqual(plan["surcharge"], 0)
        results = json.dumps([info, plan, self.ok("get_status"), self.ok("check_rules", plan_id=plan["plan_id"])])
        self.assertNotIn("19:30", results)

    def test_same_inputs_same_results(self):
        logs = []
        for _ in range(2):
            self.start("supplier_cancels")
            self.place(self.plan()["best_plan_id"])
            store.advance_clock(self.db, f"{TOMORROW} 05:00")
            self.ok("get_status")
            self.ok("ask_supplier", supplier="B", item="Croissant", quantity=98,
                    delivery_date=TOMORROW, slot="morning")
            conn = store.open_store(self.db)
            logs.append([tuple(row) for row in conn.execute("SELECT * FROM tool_log")])
            conn.close()
        self.assertEqual(logs[0], logs[1])

    def test_bad_input_is_refused_not_crashed(self):
        self.start("normal_day")
        self.refused("UNKNOWN_TOOL", "approve_plan", plan_id="P1")
        self.refused("BAD_INPUT", "get_status", cafe="Downtown")
        self.refused("BAD_INPUT", "get_supplier_info", item="Pizza", delivery_date=TOMORROW)
        self.refused("BAD_INPUT", "forecast_demand", item="Muffin", for_date="tomorrow")
        self.refused("BAD_INPUT", "request_approval", plan_id="P1", reasons="not a list")
        self.refused("UNKNOWN_PLAN", "execute_plan", plan_id="P99")

    def test_every_call_is_logged_even_refusals(self):
        self.start("normal_day")
        self.call("execute_plan", plan_id="P99")
        conn = store.open_store(self.db)
        row = conn.execute("SELECT * FROM tool_log").fetchone()
        conn.close()
        self.assertEqual((row["tool"], json.loads(row["result"])["code"]), ("execute_plan", "UNKNOWN_PLAN"))

    def test_eight_tools_each_with_a_description(self):
        self.assertEqual(len(TOOLS), 8)
        self.assertTrue(all(tool["description"].strip() for tool in TOOLS.values()))


class ClockTests(CafeTest):

    def test_clock_only_moves_forward(self):
        self.start("normal_day")
        with self.assertRaises(ValueError):
            store.advance_clock(self.db, f"{TODAY} 18:00")

    def test_delivery_and_expiry(self):
        self.start("normal_day")
        self.place(self.plan()["best_plan_id"])
        self.assertEqual(self.stock("Campus")["units"], 0)
        store.advance_clock(self.db, f"{TOMORROW} 06:00")
        self.assertEqual(self.stock("Campus")["units"], 33)
        store.advance_clock(self.db, "2026-01-07 06:00")   # croissants last one day
        self.assertEqual(self.stock("Campus")["units"], 0)


if __name__ == "__main__":
    unittest.main()
