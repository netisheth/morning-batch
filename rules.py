"""The rule checks. check_rules, request_approval and execute_plan all use
check_plan, so they can never disagree about what is allowed."""
import json

import settings
import store
from planner import published_delivery


class Refused(Exception):
    """Raised by a tool to say no. call_tool turns it into a normal result."""

    def __init__(self, code, reason, next_step):
        super().__init__(reason)
        self.failure = failure(code, reason, next_step)


def failure(code, reason, next_step):
    return {"code": code, "reason": reason, "next_step": next_step}


def check_plan(conn, plan):
    """Return a list of failed rules. An empty list means the plan passes."""
    if plan["units"] <= 0:
        return [failure("NOTHING_TO_DO", "The plan has no units", "No action is needed")]
    if plan["kind"] == "order":
        failures = check_supplier_terms(conn, plan) + check_order_limit(conn, plan)
    else:
        failures = check_transfer(conn, plan)
    return failures + check_not_rejected_before(conn, plan)


# ---------- Orders ----------

def find_waiver(conn, plan):
    """A recorded exception counts only for this exact quantity, day and slot."""
    return conn.execute(
        """SELECT * FROM waivers WHERE supplier = ? AND item = ? AND quantity = ?
           AND delivery_date = ? AND slot = ? AND expires_at > ?
           ORDER BY expires_at DESC, rowid DESC LIMIT 1""",
        [plan["supplier"], plan["item"], plan["units"], plan["delivery_date"],
         plan["slot"], store.get_now(conn)]).fetchone()


def check_supplier_terms(conn, plan):
    name = plan["supplier"]
    supplier = conn.execute("SELECT * FROM suppliers WHERE supplier = ?", [name]).fetchone()
    sold = conn.execute("SELECT 1 FROM prices WHERE supplier = ? AND item = ?",
                        [name, plan["item"]]).fetchone()
    if not sold:
        return [failure("NOT_SOLD", f"Supplier {name} does not sell {plan['item']}",
                        "Choose another supplier")]

    waiver = find_waiver(conn, plan)
    if waiver:
        # The manager must approve the real price, including any surcharge.
        if waiver["surcharge"] != plan["surcharge"]:
            return [failure("COST_OUT_OF_DATE",
                            f"The waiver adds ${waiver['surcharge']:.2f}, which this plan leaves out",
                            "Run optimize_plan again to get a plan with the right cost")]
        return []

    failures = []
    delivery_at, order_by = published_delivery(supplier, plan["delivery_date"], plan["slot"])
    if delivery_at is None:
        failures.append(failure("SLOT_NOT_OFFERED",
                                f"Supplier {name} does not offer {plan['slot']} delivery",
                                "Ask the supplier for this time or choose another slot"))
    elif store.get_now(conn) >= order_by:
        failures.append(failure("PAST_CUTOFF", f"Supplier {name} stopped taking these orders at {order_by}",
                                "Choose another supplier or slot"))
    if plan["units"] < supplier["minimum"]:
        failures.append(failure("BELOW_MINIMUM",
                                f"Supplier {name} requires {supplier['minimum']}; plan has {plan['units']}",
                                "Ask for a waiver or choose another supplier"))
    return failures


def check_order_limit(conn, plan):
    replaced_id = plan["replaces_order_id"]
    if replaced_id:
        # Check the claim, or "replacement" would be a way around the limit.
        canceled = conn.execute(
            """SELECT 1 FROM orders WHERE order_id = ? AND status = 'canceled'
               AND item = ? AND delivery_date = ?""",
            [replaced_id, plan["item"], plan["delivery_date"]]).fetchone()
        used = conn.execute("SELECT 1 FROM orders WHERE replaces_order_id = ?", [replaced_id]).fetchone()
        if not canceled or used:
            return [failure("NOT_A_REPLACEMENT",
                            f"{replaced_id} is not a canceled {plan['item']} order still waiting for a replacement",
                            "Check the order in get_status, or plan this as a normal order")]
        if not settings.REPLACEMENTS_COUNT_TOWARD_LIMIT:
            return []

    # Any slot other than "morning" arrives during the day, so it is the midday order.
    order_round = "morning" if plan["slot"] == "morning" else "midday"
    placed = 0
    for order in conn.execute("SELECT * FROM orders WHERE delivery_date = ?", [plan["delivery_date"]]):
        same_round = (order["slot"] == "morning") == (order_round == "morning")
        exempt = order["replaces_order_id"] and not settings.REPLACEMENTS_COUNT_TOWARD_LIMIT
        if same_round and not exempt:
            placed += 1
    limit = settings.ORDERS_PER_DAY[order_round]
    if placed >= limit:
        return [failure("ORDER_LIMIT_REACHED",
                        f"{placed} of {limit} {order_round} orders already placed for {plan['delivery_date']}",
                        "Consider a transfer or the other delivery slot")]
    return []


# ---------- Transfers ----------

def check_transfer(conn, plan):
    failures = []
    today = store.get_today(conn)
    moved = conn.execute("SELECT * FROM transfers WHERE date = ?", [today]).fetchall()

    if len(moved) >= settings.TRANSFERS_PER_DAY:
        failures.append(failure("TRANSFER_LIMIT_REACHED",
                                f"{len(moved)} of {settings.TRANSFERS_PER_DAY} transfers already made today",
                                "Ask the manager whether to raise the limit, or wait"))

    for earlier in moved:
        is_reverse = (earlier["item"] == plan["item"] and earlier["from_cafe"] == plan["to_cafe"]
                      and earlier["to_cafe"] == plan["from_cafe"])
        if is_reverse and not settings.ALLOW_MOVING_BACK:
            failures.append(failure("MOVING_BACK",
                                    f"{plan['item']} already moved from {plan['to_cafe']} to {plan['from_cafe']} today",
                                    "Use another cafe or a midday order"))
            break

    # Read stock now, not from the plan: it may have sold since the plan was made.
    stock = store.read_stock(conn, plan["from_cafe"], plan["item"], today)
    if stock["flag"] != "counted":
        failures.append(failure("SENDER_NOT_COUNTED",
                                f"{plan['from_cafe']} has no real count of {plan['item']}",
                                "Ask the cafe for a count before moving stock"))
    elif stock["units"] < plan["units"]:
        failures.append(failure("NOT_ENOUGH_STOCK",
                                f"{plan['from_cafe']} has {stock['units']} left; plan moves {plan['units']}",
                                "Run optimize_plan again on current stock"))
    return failures


# ---------- Both ----------

def check_not_rejected_before(conn, plan):
    rejected = conn.execute(
        """SELECT plans.* FROM approvals JOIN plans USING (plan_id)
           WHERE decision = 'rejected' AND substr(decided_at, 1, 10) = ?""",
        [store.get_today(conn)])
    for old in rejected:
        same_request = all(old[key] == plan[key] for key in
                           ("kind", "item", "supplier", "slot", "delivery_date", "from_cafe", "to_cafe"))
        change = abs(plan["units"] - old["units"]) / old["units"]
        if same_request and change < settings.REJECTED_CHANGE_NEEDED:
            return [failure("ALREADY_REJECTED",
                            f"The manager rejected this today at {old['units']} units; this has {plan['units']}",
                            "Offer a different option, or wait until the numbers really change")]
    return []


def approval_deadline(conn, plan):
    """When an approval stops being valid. Set by code, so the agent cannot stretch it."""
    now = store.get_now(conn)
    half_hour = store.add_minutes(now, settings.APPROVAL_MINUTES)
    if plan["kind"] == "transfer":
        return half_hour
    waiver = find_waiver(conn, plan)
    if waiver:
        order_by = waiver["expires_at"]
    else:
        supplier = conn.execute("SELECT * FROM suppliers WHERE supplier = ?", [plan["supplier"]]).fetchone()
        _, order_by = published_delivery(supplier, plan["delivery_date"], plan["slot"])
    return order_by if plan["slot"] == "morning" else min(half_hour, order_by)


def load_plan(conn, plan_id):
    row = conn.execute("SELECT * FROM plans WHERE plan_id = ?", [plan_id]).fetchone()
    if row is None:
        raise Refused("UNKNOWN_PLAN", f"There is no plan {plan_id}", "Run optimize_plan first")
    plan = dict(row)
    plan["quantities"] = json.loads(plan["quantities"])
    plan["assumptions"] = json.loads(plan["assumptions"])
    return plan
