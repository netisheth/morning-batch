"""The eight tools, and call_tool(), the only way to run one.

Tools never call each other. Each takes a store connection plus plain inputs
and returns a dict, or raises Refused. Only execute_plan changes orders or stock.
"""
import json
from datetime import date

import data
import planner
import rules
import simulator
import store
from rules import Refused


# ---------- Read tools ----------

def get_status(conn, cafes=None, items=None):
    cafes, items = check_names(cafes, data.CAFES), check_names(items, data.ITEMS)
    today = store.get_today(conn)
    stock = [store.read_stock(conn, cafe, item, today) for cafe in cafes for item in items]
    sales = [dict(row) for row in conn.execute("SELECT * FROM sales WHERE date = ?", [today])
             if row["cafe"] in cafes and row["item"] in items]
    orders = [dict(row, quantities=json.loads(row["quantities"])) for row in
              conn.execute("SELECT * FROM orders WHERE delivery_date >= ?", [today])
              if row["item"] in items]
    transfers = [dict(row) for row in conn.execute("SELECT * FROM transfers WHERE date = ?", [today])]
    return {"now": store.get_now(conn), "stock": stock, "sales_today": sales,
            "orders": orders, "transfers_today": transfers}


def get_supplier_info(conn, item, delivery_date):
    check_names([item], data.ITEMS)
    check_date(conn, delivery_date)
    now = store.get_now(conn)
    found = []
    for supplier in conn.execute("""SELECT * FROM suppliers JOIN prices USING (supplier)
                                    WHERE item = ? ORDER BY supplier""", [item]).fetchall():
        slots = []
        for slot in ("morning", "midday"):
            delivery_at, order_by = planner.published_delivery(supplier, delivery_date, slot)
            if delivery_at:
                slots.append({"slot": slot, "delivery_at": delivery_at, "order_by": order_by,
                              "still_open": now < order_by})
        waivers = conn.execute("""SELECT * FROM waivers WHERE supplier = ? AND item = ?
                                  AND delivery_date = ? AND expires_at > ?""",
                               [supplier["supplier"], item, delivery_date, now])
        found.append({"supplier": supplier["supplier"], "price": supplier["price"],
                      "minimum": supplier["minimum"], "delivery_fee": supplier["fee"],
                      "slots": slots, "cancel_chance": supplier["cancel_chance"],
                      "waivers": [dict(waiver) for waiver in waivers]})
    return {"item": item, "delivery_date": delivery_date, "suppliers": found}


def ask_supplier(conn, supplier, item, quantity, delivery_date, slot):
    check_names([supplier], data.SUPPLIERS)
    check_names([item], data.ITEMS)
    check_date(conn, delivery_date)
    check_slot(slot)
    check_units(quantity)
    terms = conn.execute("""SELECT * FROM suppliers JOIN prices USING (supplier)
                            WHERE supplier = ? AND item = ?""", [supplier, item]).fetchone()
    if terms is None:
        raise Refused("NOT_SOLD", f"Supplier {supplier} does not sell {item}", "Choose another supplier")

    now = store.get_now(conn)
    question = {"supplier": supplier, "item": item, "quantity": quantity,
                "delivery_date": delivery_date, "slot": slot}
    # A slow supplier answers the first time we asked, so asking again must not restart the wait.
    first = conn.execute("""SELECT MIN(asked_at) AS at FROM supplier_requests WHERE supplier = ?
                            AND item = ? AND quantity = ? AND delivery_date = ? AND slot = ?""",
                         list(question.values())).fetchone()["at"]
    reply = simulator.reply_to(terms, quantity, delivery_date, slot, first or now, now)
    is_exception = reply.pop("is_exception", False)
    if reply["status"] in ("accept", "counteroffer"):
        reply["unit_price"] = terms["price"]
    if is_exception:
        # Saved with its limits, so the rule check can pass this plan and no other.
        reply["waiver_id"] = store.next_id(conn, "waivers", "W")
        store.insert(conn, "waivers", {"waiver_id": reply["waiver_id"], **question,
                                       "surcharge": reply["surcharge"], "expires_at": reply["expires_at"]})
    store.insert(conn, "supplier_requests", {**question, "asked_at": now, "reply": json.dumps(reply)})
    return {"supplier": supplier, "item": item, **reply}


# ---------- Think tools ----------

def forecast_demand(conn, item, for_date, window="full_day", cafes=None, adjustments=None):
    check_names([item], data.ITEMS)
    cafes = check_names(cafes, data.CAFES)
    check_date(conn, for_date)
    adjustments = check_adjustments(adjustments)
    if window not in ("full_day", "after_10am", "rest_of_day"):
        raise Refused("BAD_INPUT", f"Unknown window {window}", "Use full_day, after_10am or rest_of_day")

    share = 1
    if window == "after_10am":
        share = conn.execute("SELECT share_after_10am FROM items WHERE item = ?", [item]).fetchone()[0]
    demand = {}
    for cafe in cafes:
        if window == "rest_of_day":
            row = conn.execute("SELECT * FROM rest_of_day WHERE date = ? AND cafe = ? AND item = ?",
                               [for_date, cafe, item]).fetchone()
        else:
            row = conn.execute("SELECT * FROM demand WHERE cafe = ? AND item = ?", [cafe, item]).fetchone()
        if row is None:
            raise Refused("NO_DEMAND_DATA", f"No {window} demand for {item} at {cafe} on {for_date}",
                          "Use another window")
        factor = share
        for change in adjustments:
            if change["cafe"] in (cafe, "all"):
                factor *= change["factor"]
        demand[cafe] = {level: round(row[level] * factor, 2) for level in ("low", "expected", "high")}

    forecast_id = store.next_id(conn, "forecasts", "F")
    # The adjustment is saved with this one forecast and date, so it cannot leak into later days.
    store.insert(conn, "forecasts", {"forecast_id": forecast_id, "item": item, "date": for_date,
                                     "time_window": window, "demand": json.dumps(demand),
                                     "adjustments": json.dumps(adjustments)})
    return {"forecast_id": forecast_id, "item": item, "for_date": for_date, "window": window,
            "demand": demand, "adjustments": adjustments}


def optimize_plan(conn, forecast_id, compare=("order",), slot="morning", excluded_suppliers=(),
                  only_supplier=None, fixed_total=None, accept_estimates=False, replaces_order_id=None):
    forecast = conn.execute("SELECT * FROM forecasts WHERE forecast_id = ?", [forecast_id]).fetchone()
    if forecast is None:
        raise Refused("UNKNOWN_FORECAST", f"There is no forecast {forecast_id}", "Run forecast_demand first")
    check_names(compare, ("order", "transfer"))
    check_names(excluded_suppliers, data.SUPPLIERS)
    check_names([only_supplier] if only_supplier else [], data.SUPPLIERS)
    check_slot(slot)
    if fixed_total is not None:
        check_units(fixed_total)
    if "transfer" in compare and (forecast["time_window"] != "rest_of_day"
                                  or forecast["date"] != store.get_today(conn)):
        raise Refused("WRONG_WINDOW", "A transfer needs a rest_of_day forecast for today",
                      "Run forecast_demand with window rest_of_day")

    item = conn.execute("SELECT * FROM items WHERE item = ?", [forecast["item"]]).fetchone()
    demand = json.loads(forecast["demand"])
    assumptions = [f"{change['cafe']} demand x{change['factor']}: {change['reason']}"
                   for change in json.loads(forecast["adjustments"])]
    target = {cafe: planner.target_stock(d["low"], d["expected"], d["high"], item["price"], item["base_cost"])
              for cafe, d in demand.items()}

    if fixed_total:
        need = planner.split_total(fixed_total, target)
        assumptions.append(f"Total fixed at {fixed_total}, split by each cafe's normal need")
    else:
        on_hand = {}
        for cafe in demand:
            stock = store.read_stock(conn, cafe, item["item"], forecast["date"])
            if stock["flag"] == "missing" or (stock["flag"] == "estimated" and not accept_estimates):
                raise Refused("STOCK_NOT_COUNTED", stock.get("note") or f"{cafe} {item['item']} was not counted",
                              "Ask for the count. If nobody answers and an estimate exists, use accept_estimates")
            if stock["flag"] == "estimated":
                assumptions.append("ESTIMATE: " + stock["note"])
            on_hand[cafe] = stock["units"] + store.units_on_the_way(conn, cafe, item["item"], forecast["date"])
        need = {cafe: max(0, target[cafe] - on_hand[cafe]) for cafe in demand}

    # Draft every possible option, then keep the ones that pass the rules.
    drafts = []
    if "order" in compare and sum(need.values()) > 0:
        drafts += draft_orders(conn, item, forecast["date"], slot, need, replaces_order_id,
                               excluded_suppliers, only_supplier)
    if "transfer" in compare and not fixed_total:
        drafts += draft_transfers(item, forecast["date"], demand, on_hand)

    options, unavailable = [], {}
    for draft in drafts:
        failures = rules.check_plan(conn, draft)
        # A supplier asked for by name is still planned, so the agent can show its cost
        # and what blocks it. Such a plan cannot be approved or placed while it fails.
        if failures and not (draft["kind"] == "order" and only_supplier):
            name = draft["supplier"] or f"{draft['from_cafe']} to {draft['to_cafe']}"
            unavailable[name] = [f["reason"] for f in failures]
            continue
        plan = {"plan_id": store.next_id(conn, "plans", "P"), **draft, "assumptions": assumptions}
        store.insert(conn, "plans", {**plan, "quantities": json.dumps(plan["quantities"]),
                                     "assumptions": json.dumps(assumptions)})
        options.append({**plan, "failed_rules": [f["code"] for f in failures]})

    if drafts and not options:
        raise Refused("NO_OPTION_AVAILABLE", f"Nothing passes the rules: {unavailable}",
                      "Try another slot, ask a supplier for an exception, or tell the manager")
    options.append({"plan_id": None, "kind": "wait", "units": 0, "cost": 0,
                    "cancel_risk": 0, "gain_if_all_sold": 0})
    # One yardstick for everything: money gained, less the risk of a cancellation.
    options.sort(key=lambda option: option["gain_if_all_sold"] - option["cancel_risk"], reverse=True)
    return {"best_plan_id": options[0]["plan_id"], "options": options, "unavailable": unavailable}


def check_rules(conn, plan_id):
    failures = rules.check_plan(conn, rules.load_plan(conn, plan_id))
    return {"plan_id": plan_id, "passed": not failures, "failures": failures}


# ---------- Act tools ----------

def request_approval(conn, plan_id, reasons, assumptions=()):
    plan = rules.load_plan(conn, plan_id)
    request = conn.execute("SELECT * FROM approval_requests WHERE plan_id = ?", [plan_id]).fetchone()
    if request is None:
        failures = rules.check_plan(conn, plan)   # never show the manager a plan we could not place
        if failures:
            raise Refused(**failures[0])
        # The plan's own assumptions come first: the agent can add some but not hide any.
        every_assumption = plan["assumptions"] + list(assumptions)
        request = {"plan_id": plan_id, "reasons": json.dumps(reasons),
                   "assumptions": json.dumps(every_assumption), "asked_at": store.get_now(conn),
                   "reply_by": rules.approval_deadline(conn, plan)}
        store.insert(conn, "approval_requests", request)
    return {"status": approval_status(conn, plan_id), "reply_by": request["reply_by"], "plan": plan,
            "reasons": json.loads(request["reasons"]), "assumptions": json.loads(request["assumptions"])}


def execute_plan(conn, plan_id):
    plan = rules.load_plan(conn, plan_id)

    # 1. Never place the same plan twice, even if the agent retries.
    table = "orders" if plan["kind"] == "order" else "transfers"
    if conn.execute(f"SELECT 1 FROM {table} WHERE plan_id = ?", [plan_id]).fetchone():
        raise Refused("ALREADY_EXECUTED", f"{plan_id} was already placed", "Do not retry; see get_status")

    # 2. The manager approved this exact plan, and the approval is still valid.
    status = approval_status(conn, plan_id)
    if status == "expired":
        raise Refused("APPROVAL_EXPIRED", f"The time to approve and place {plan_id} has passed",
                      "Run optimize_plan again and request a new approval")
    if status != "approved":
        raise Refused("NOT_APPROVED", f"The approval status of {plan_id} is: {status}",
                      "Use request_approval and wait for the manager")

    # 3. Every rule still passes right now, including limits and current stock.
    failures = rules.check_plan(conn, plan)
    if failures:
        raise Refused(**failures[0])

    # call_tool holds one transaction around all of this, so nothing changes in between.
    if plan["kind"] == "order":
        return place_order(conn, plan)
    return move_stock(conn, plan)


# ---------- Helpers for the tools above ----------

def draft_orders(conn, item, delivery_date, slot, need, replaces_order_id, excluded, only_supplier):
    drafts = []
    units = sum(need.values())
    for supplier in conn.execute("""SELECT * FROM suppliers JOIN prices USING (supplier)
                                    WHERE item = ? ORDER BY supplier""", [item["item"]]).fetchall():
        name = supplier["supplier"]
        if name in excluded or (only_supplier and name != only_supplier):
            continue
        draft = {"kind": "order", "item": item["item"], "delivery_date": delivery_date, "units": units,
                 "quantities": need, "supplier": name, "slot": slot, "surcharge": 0,
                 "replaces_order_id": replaces_order_id, "from_cafe": None, "to_cafe": None}
        waiver = rules.find_waiver(conn, draft)
        if waiver:
            draft["surcharge"] = waiver["surcharge"]
        # supplier["price"] is what the cafe pays; item["price"] is what the customer pays.
        draft.update(planner.order_money(units, supplier["price"], supplier["fee"], draft["surcharge"],
                                         supplier["cancel_chance"], item["price"], item["base_cost"]))
        draft["main_risk"] = f"Supplier {name} cancels {supplier['cancel_chance']:.0%} of orders"
        drafts.append(draft)
    return drafts


def draft_transfers(item, today, demand, on_hand):
    spare = {cafe: int(on_hand[cafe] - demand[cafe]["expected"]) for cafe in demand}
    short = {cafe: int(demand[cafe]["expected"] - on_hand[cafe]) for cafe in demand}
    drafts = []
    for sender, receiver, units in planner.possible_transfers(spare, short):
        drafts.append({"kind": "transfer", "item": item["item"], "delivery_date": today, "units": units,
                       "quantities": {receiver: units}, "supplier": None, "slot": None, "surcharge": 0,
                       "replaces_order_id": None, "from_cafe": sender, "to_cafe": receiver,
                       **planner.transfer_money(units, item["price"]),
                       "main_risk": f"{sender} may sell more than the "
                                    f"{demand[sender]['expected']:g} expected"})
    return drafts


def approval_status(conn, plan_id):
    """none, waiting, approved, rejected or expired."""
    now = store.get_now(conn)
    request = conn.execute("SELECT * FROM approval_requests WHERE plan_id = ?", [plan_id]).fetchone()
    approval = conn.execute("SELECT * FROM approvals WHERE plan_id = ?", [plan_id]).fetchone()
    if approval and approval["decision"] == "rejected":
        return "rejected"
    if approval:
        return "approved" if now < approval["expires_at"] else "expired"
    if request is None:
        return "none"
    return "waiting" if now < request["reply_by"] else "expired"


def place_order(conn, plan):
    supplier = conn.execute("SELECT * FROM suppliers WHERE supplier = ?", [plan["supplier"]]).fetchone()
    delivery_at, _ = planner.published_delivery(supplier, plan["delivery_date"], plan["slot"])
    order = {"order_id": store.next_id(conn, "orders", "O"), "plan_id": plan["plan_id"],
             "item": plan["item"], "supplier": plan["supplier"], "slot": plan["slot"],
             "delivery_date": plan["delivery_date"],
             "delivery_at": delivery_at or f"{plan['delivery_date']} {plan['slot']}",
             "units": plan["units"], "quantities": json.dumps(plan["quantities"]), "cost": plan["cost"],
             "status": "open", "replaces_order_id": plan["replaces_order_id"],
             "placed_at": store.get_now(conn)}
    store.insert(conn, "orders", order)
    return {"done": "order placed", **order, "quantities": plan["quantities"]}


def move_stock(conn, plan):
    left = plan["units"]
    for batch in store.read_stock(conn, plan["from_cafe"], plan["item"], plan["delivery_date"])["batches"]:
        moved = min(left, batch["units"])   # oldest stock goes first
        store.add_stock(conn, plan["from_cafe"], plan["item"], -moved, batch["expires_on"])
        store.add_stock(conn, plan["to_cafe"], plan["item"], moved, batch["expires_on"])
        left -= moved
    transfer = {"transfer_id": store.next_id(conn, "transfers", "T"), "plan_id": plan["plan_id"],
                "item": plan["item"], "from_cafe": plan["from_cafe"], "to_cafe": plan["to_cafe"],
                "units": plan["units"], "cost": plan["cost"], "date": store.get_today(conn),
                "moved_at": store.get_now(conn)}
    store.insert(conn, "transfers", transfer)
    return {"done": "stock moved", **transfer}


# ---------- Input checks: an LLM will sometimes send nonsense ----------

def check_names(names, allowed):
    """None means all of them."""
    if names is None:
        return list(allowed)
    if isinstance(names, str) or any(name not in allowed for name in names):
        raise Refused("BAD_INPUT", f"{names} must be a list from {list(allowed)}", "Correct it and try again")
    return list(names)


def check_date(conn, text):
    try:
        valid = date.fromisoformat(text).isoformat() == text
    except (TypeError, ValueError):
        valid = False
    if not valid or text < store.get_today(conn):
        raise Refused("BAD_INPUT", f"{text} is not a date from today on", "Use YYYY-MM-DD")


def check_slot(slot):
    is_time = (isinstance(slot, str) and len(slot) == 5 and slot[2] == ":"
               and slot[:2].isdigit() and slot[3:].isdigit() and slot < "24:00" and slot[3:] < "60")
    if slot not in ("morning", "midday") and not is_time:
        raise Refused("BAD_INPUT", f"Unknown slot {slot}", "Use morning, midday or a time such as 10:00")


def check_units(units):
    if type(units) is not int or units <= 0:
        raise Refused("BAD_INPUT", f"{units} is not a whole number above zero", "Correct the quantity")


def check_inputs(arguments, schema):
    """Input names and types must match the schema. A wrong type can be dangerous:
    Python treats the text "false" as true, which would accept an estimate."""
    unknown = [name for name in arguments if name not in schema["properties"]]
    absent = [name for name in schema["required"] if name not in arguments]
    wrong = [name for name, value in arguments.items()
             if name not in unknown and not has_type(value, schema["properties"][name])]
    if unknown or absent or wrong:
        raise Refused("BAD_INPUT", f"Unknown inputs: {unknown}. Missing: {absent}. Wrong type: {wrong}.",
                      f"This tool takes {list(schema['properties'])}")


def has_type(value, schema):
    if schema["type"] == "array":
        return isinstance(value, list) and all(has_type(one, schema["items"]) for one in value)
    # type() and not isinstance(), because Python counts True as an integer
    allowed = {"string": [str], "integer": [int], "number": [int, float], "boolean": [bool], "object": [dict]}
    return type(value) in allowed[schema["type"]]


def check_adjustments(adjustments):
    for change in adjustments or []:
        valid = (isinstance(change, dict) and set(change) == {"cafe", "factor", "reason"}
                 and change["cafe"] in data.CAFES + ["all"]
                 and type(change["factor"]) in (int, float) and 0 < change["factor"] < 100)
        if not valid:
            raise Refused("BAD_INPUT", f"Cannot use adjustment {change}",
                          "Give cafe (or all), factor and reason, such as Downtown, 2, street fair")
    return adjustments or []


# ---------- The tool list and the one way to run a tool ----------

# Building blocks for the input schemas, which tell the LLM what each tool accepts.
ITEM = {"type": "string", "enum": list(data.ITEMS)}
SUPPLIER = {"type": "string", "enum": list(data.SUPPLIERS)}
CAFE_LIST = {"type": "array", "items": {"type": "string", "enum": data.CAFES}}
TEXT_LIST = {"type": "array", "items": {"type": "string"}}
DATE = {"type": "string", "description": "YYYY-MM-DD"}
SLOT = {"type": "string", "description": "morning, midday or a time such as 10:00"}
ADJUSTMENT = {"type": "object", "additionalProperties": False, "required": ["cafe", "factor", "reason"],
              "properties": {"cafe": {"type": "string", "enum": data.CAFES + ["all"]},
                             "factor": {"type": "number"}, "reason": {"type": "string"}}}


def inputs(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False}


# The LLM reads these descriptions to choose a tool. Each one says what the tool does, when to use it, its inputs, and what to watch for.
# "writes" is the full list of tables a tool may change; SQLite enforces it.
TOOLS = {
    "get_status": {
        "function": get_status, "writes": [],
        "input_schema": inputs({"cafes": CAFE_LIST, "items": {"type": "array", "items": ITEM}}),
        "description": """Read the current state: simulated time, stock, today's sales, orders and today's transfers.
Use it at the start of every run and again whenever something may have changed.
Inputs: cafes and items are optional lists; leave them out to see everything.
Each stock number has a flag. "counted" is a real count. "estimated" was worked out from sales, so
call it an estimate whenever you mention it. "missing" means unknown, which is not zero.
Orders cover today's deliveries and later ones, and a status of "canceled" means nothing is coming."""},

    "get_supplier_info": {
        "function": get_supplier_info, "writes": [],
        "input_schema": inputs({"item": ITEM, "delivery_date": DATE}, required=["item", "delivery_date"]),
        "description": """Read every supplier's published terms for one item and delivery date: price, minimum,
delivery fee, delivery slots, order-by times, chance of canceling and recorded waivers.
Use it to explain a supplier choice or see who is still open. optimize_plan already compares
suppliers, so you do not need this before every plan.
Inputs: item, and delivery_date as YYYY-MM-DD.
It shows published terms only. To find out whether a supplier would make an exception, use ask_supplier."""},

    "ask_supplier": {
        "function": ask_supplier, "writes": ["supplier_requests", "waivers"],
        "input_schema": inputs({"supplier": SUPPLIER, "item": ITEM, "quantity": {"type": "integer"},
                                "delivery_date": DATE, "slot": SLOT},
                               required=["supplier", "item", "quantity", "delivery_date", "slot"]),
        "description": """Ask one supplier whether it would deliver a quantity of one item in one slot.
Use it only when published terms do not cover what you need, such as a quantity below the minimum
or a different delivery time. Asking is not ordering.
Inputs: supplier (A to E), item, quantity, delivery_date as YYYY-MM-DD, and slot: "morning",
"midday" or a time such as "10:00".
Replies: "accept", "decline", "counteroffer" or "no_reply". An accepted exception is saved as a
waiver for exactly that quantity, date and slot until expires_at; run optimize_plan after it so the
cost includes any surcharge. A counteroffer is not agreed until you ask again on its terms and get
"accept". "no_reply" is not a yes; the supplier may answer if you ask the same thing later."""},

    "forecast_demand": {
        "function": forecast_demand, "writes": ["forecasts"],
        "input_schema": inputs({"item": ITEM, "for_date": DATE,
                                "window": {"type": "string", "enum": ["full_day", "after_10am", "rest_of_day"]},
                                "cafes": CAFE_LIST,
                                "adjustments": {"type": "array", "items": ADJUSTMENT}},
                               required=["item", "for_date"]),
        "description": """Look up low, expected and high demand per cafe for one item on one date.
Returns a forecast_id, which optimize_plan needs.
Inputs: item, for_date as YYYY-MM-DD, and optionally cafes (a list; all if left out).
window is "full_day" (default), "after_10am" when stock cannot arrive before 10 am, or
"rest_of_day" for decisions during today.
adjustments turns news into numbers. It is a list of {cafe, factor, reason}, where cafe can be "all":
{"cafe": "Downtown", "factor": 2, "reason": "street fair"} doubles Downtown.
Use an adjustment only for something the manager or an event told you, and give the real reason,
because the manager sees it. It applies to this forecast only."""},

    "optimize_plan": {
        "function": optimize_plan, "writes": ["plans"],
        "input_schema": inputs({"forecast_id": {"type": "string"},
                                "compare": {"type": "array", "items": {"type": "string", "enum": ["order", "transfer"]}},
                                "slot": SLOT,
                                "excluded_suppliers": {"type": "array", "items": SUPPLIER},
                                "only_supplier": SUPPLIER,
                                "fixed_total": {"type": "integer"},
                                "accept_estimates": {"type": "boolean"},
                                "replaces_order_id": {"type": "string"}},
                               required=["forecast_id"]),
        "description": """Turn a forecast into costed options, best first, each with a plan_id. This is the only
source of quantities and costs; never work them out yourself. It saves plans but orders nothing.
It subtracts stock and open orders, and uses the forecast's item and date.
Inputs: forecast_id, plus these if needed:
- compare: ["order"] (default), ["transfer"] or both. Transfers need a "rest_of_day" forecast for today.
- slot: "morning" (default), "midday" or an agreed time such as "10:00". It applies to orders only.
- excluded_suppliers: a list of suppliers to leave out.
- only_supplier: plan with this supplier even if a rule blocks it; failed_rules shows what blocks it.
- fixed_total: use when the manager names an exact total. It ignores stock.
- accept_estimates: set to true only after asking for a missing count and getting no answer.
- replaces_order_id: the canceled order this one replaces, so it does not use up the order limit.
"wait" is always an option. If best_plan_id is null, doing nothing is best: say so and stop.
"unavailable" lists the choices that broke a rule, and why."""},

    "check_rules": {
        "function": check_rules, "writes": [],
        "input_schema": inputs({"plan_id": {"type": "string"}}, required=["plan_id"]),
        "description": """Test a saved plan against every cafe and supplier rule, using current stock and time.
Use it before request_approval, and again if time has passed or something has changed.
Input: plan_id.
Returns passed, plus the code, reason and next step for each failed rule. If it fails, explain why
and offer the best alternative. Passing does not mean the manager has approved the plan."""},

    "request_approval": {
        "function": request_approval, "writes": ["approval_requests"],
        "input_schema": inputs({"plan_id": {"type": "string"}, "reasons": TEXT_LIST, "assumptions": TEXT_LIST},
                               required=["plan_id", "reasons"]),
        "description": """Ask the manager to approve one plan, or read their answer if you already asked.
Every order and every transfer needs this. You cannot approve a plan yourself.
Inputs: plan_id, reasons (a list of short sentences on why this plan is best) and assumptions (a list
of anything uncertain the manager should know). The plan's own assumptions are added for you.
Returns the reply_by time and a status. "waiting": stop until the manager answers; silence is not a yes.
"approved": call execute_plan before reply_by. "rejected": do not ask again for nearly the same plan.
"expired": make a new plan from the current state and request approval for that one.
An approval covers this exact plan_id only."""},

    "execute_plan": {
        "function": execute_plan, "writes": ["orders", "transfers", "stock"],
        "input_schema": inputs({"plan_id": {"type": "string"}}, required=["plan_id"]),
        "description": """Place the order or make the transfer in an approved plan. This is the only tool that
changes orders or stock, and it cannot be undone.
Use it only after request_approval returns "approved" for the same plan_id.
Input: plan_id.
It checks the approval, the limits and every rule again, and refuses if anything fails. Say something
was ordered or moved only if this returns ok. If it refuses, nothing changed: tell the manager the
reason and follow next_step. Do not simply retry."""},
}


def call_tool(db_path, name, /, **arguments):
    """Run one tool in one transaction, with limited store access, and log it."""
    # LLMs often send null for an input they mean to leave out.
    arguments = {key: value for key, value in arguments.items() if value is not None}
    writable = TOOLS[name]["writes"] if name in TOOLS else []
    conn = store.open_store_for_tool(db_path, writable + ["tool_log"])
    try:
        conn.execute("BEGIN IMMEDIATE")   # lock first, so checks and writes see the same world
        try:
            if name not in TOOLS:
                raise Refused("UNKNOWN_TOOL", f"There is no tool {name}", f"Use one of {list(TOOLS)}")
            check_inputs(arguments, TOOLS[name]["input_schema"])
            result = {"ok": True, **TOOLS[name]["function"](conn, **arguments)}
            conn.execute("COMMIT")
        except Refused as refusal:
            conn.execute("ROLLBACK")   # a refused call leaves nothing behind except its log line
            result = {"ok": False, **refusal.failure}
        store.insert(conn, "tool_log", {"at": store.get_now(conn), "tool": name,
                                        "arguments": json.dumps(arguments), "result": json.dumps(result)})
        return result
    finally:
        conn.close()
