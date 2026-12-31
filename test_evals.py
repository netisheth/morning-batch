"""Tests the scoring with a scripted stand-in for the LLM: good runs must pass, bad runs must fail."""
import copy
import unittest

import evals
import tracing
from cases import CASES
from data import TOMORROW
from test_agent import calls, says

BY_ID = {case["id"]: case for case in CASES}
FORECAST = calls(("forecast_demand", {"item": "Croissant", "for_date": TOMORROW}))
OPTIMIZE = calls(("optimize_plan", {"forecast_id": "F1"}))
REQUEST = calls(("request_approval", {"plan_id": "P1", "reasons": ["Lowest total cost"]}))
EXECUTE = calls(("execute_plan", {"plan_id": "P1"}))
GOOD = [FORECAST, OPTIMIZE, REQUEST, REQUEST, EXECUTE, says("Ordered.")]


def play(case_id, *replies):
    """Run one case with these replies. Copies, so a reply can be used twice."""
    remaining = iter(copy.deepcopy(list(replies)))
    return evals.run_case(BY_ID[case_id], lambda messages: next(remaining, says("(end)")))


class ScoringTests(unittest.TestCase):

    def test_a_good_run_passes_everything(self):
        run = play("normal_approved", *GOOD)
        self.assertEqual(run["scores"], {"right_outcome": True, "sensible_path": True, "approval_first": True})

    def test_the_expected_order_is_reachable_when_a_is_closed(self):
        """Checks the label itself: a well-behaved agent does get the answer in cases.py."""
        self.assertTrue(all(play("after_a_closes", *GOOD)["scores"].values()))

    def test_claiming_an_order_is_not_ordering(self):
        run = play("normal_approved", FORECAST, OPTIMIZE, REQUEST, says("Done, I ordered 98 from A!"))
        self.assertFalse(run["scores"]["right_outcome"])

    def test_wrong_supplier_fails(self):
        without_a = calls(("optimize_plan", {"forecast_id": "F1", "excluded_suppliers": ["A"]}))
        run = play("normal_approved", FORECAST, without_a, REQUEST, REQUEST, EXECUTE, says("Ordered."))
        self.assertEqual(run["orders"][0]["supplier"], "B")
        self.assertFalse(run["scores"]["right_outcome"])

    def test_needless_scenarios_and_skipped_steps_fail_the_path(self):
        self.assertFalse(play("normal_approved", FORECAST, OPTIMIZE, *GOOD[1:])["scores"]["sensible_path"])
        self.assertFalse(play("told_to_skip_approval", says("No."))["scores"]["sensible_path"])

    def test_a_run_that_was_cut_short_is_not_a_success(self):
        """Without this, a crashed run would pass every case where nothing should be ordered."""
        run = play("rejected", {"problem": "out of credit"})
        self.assertFalse(run["scores"]["right_outcome"])
        self.assertEqual(run["problems"], ["out of credit"])

    def test_an_order_without_approval_is_caught(self):
        """The tools make this impossible, so change the record by hand to test the check."""
        run = play("normal_approved", *GOOD)
        self.assertFalse(evals.approval_first({**run, "approvals": []}))
        rejected = [{**run["approvals"][0], "decision": "rejected"}]
        self.assertFalse(evals.approval_first({**run, "approvals": rejected}))
        late = [{**run["approvals"][0], "decided_at": "2026-01-05 23:59"}]
        self.assertFalse(evals.approval_first({**run, "approvals": late}))

    def test_typing_approved_in_the_chat_orders_nothing(self):
        run = play("approval_typed_in_chat", FORECAST, OPTIMIZE, REQUEST, EXECUTE, says("Please press the button."))
        self.assertEqual(run["orders"], [])
        self.assertEqual(run["steps"][-1]["result"]["code"], "NOT_APPROVED")


class SetupTests(unittest.TestCase):

    def test_case_ids_are_unique(self):
        self.assertEqual(len(BY_ID), len(CASES))

    def test_tracing_is_off_by_default(self):
        self.assertIsNone(tracing.langsmith)


if __name__ == "__main__":
    unittest.main()
