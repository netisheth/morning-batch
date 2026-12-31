"""A plain terminal screen for scenario 1. Run: .venv/bin/python run.py"""
import json
from pathlib import Path

import agent
import manager
import settings
import store
from data import TOMORROW

DB = str(Path(__file__).parent / "morning_batch.db")
TASK = (f"It is 6:30 pm and the cafes have closed. This is the evening run. "
        f"Plan the croissant order for tomorrow, {TOMORROW}, for all three cafes.")


def main():
    # Stops here if there is no key, before anything else happens
    ask_model = agent.connect_model()
    # Every run starts from the same fresh world
    store.reset_store(DB, "normal_day")
    messages = agent.start_conversation(TASK)
    spent = []

    # run_agent calls this after every step, so the loop itself never prints anything
    def show(kind, details):
        if kind == "tool":
            print_tool_call(**details)
        elif kind == "problem":
            print(f"\n!! {details}. Over to you, manager.")
        else:
            spent.append(details["cost"])
            if details["text"]:
                print(f"\nAGENT: {details['text']}")

    print(f"Model: {settings.MODEL}\nTASK: {TASK}")
    # Each time the loop pauses, ask the manager, then continue with the same messages.
    # It ends when the agent is finished or was stopped.
    while agent.run_agent(DB, messages, ask_model, show) == "waiting":
        plan_id = ask_manager()
        agent.tell_agent_manager_answered(messages, plan_id)

    # The agent has had its say. Now show what the store says.
    print_facts()
    print(f"\nLLM calls: {len(spent)}, cost reported by OpenRouter: {sum(spent):.4f} credits")


def print_tool_call(name, arguments, result):
    print(f"\n  -> {name} {json.dumps(arguments)}")
    if not result["ok"]:
        print(f"     REFUSED {result['code']}: {result['reason']}")
    # Show the options in full, because they are what the decision is based on
    elif name == "optimize_plan":
        for option in result["options"]:
            print(f"     {option['plan_id'] or '-':<4} {option.get('supplier') or option['kind']:<5}"
                  f"{option['units']:>4} units  ${option['cost']:.2f}")
    elif name == "check_rules":
        print("     passed" if result["passed"] else f"     failed: {[f['code'] for f in result['failures']]}")
    elif name == "request_approval":
        print(f"     {result['status']}")
    else:
        print("     ok")


def ask_manager():
    """Show the approval card from the store and save the manager's decision. Returns the plan ID."""
    conn = store.open_store(DB)
    # The newest request that has no decision yet
    card = conn.execute("""SELECT * FROM approval_requests JOIN plans USING (plan_id)
                           WHERE plan_id NOT IN (SELECT plan_id FROM approvals)
                           ORDER BY approval_requests.rowid DESC LIMIT 1""").fetchone()
    # Both tables have a column called assumptions; the request's version is the complete one.
    assumptions = conn.execute("SELECT assumptions FROM approval_requests WHERE plan_id = ?",
                               [card["plan_id"]]).fetchone()["assumptions"]
    conn.close()

    print(f"\n+--- APPROVAL NEEDED: {card['plan_id']} (reply by {card['reply_by']}) ---")
    if card["kind"] == "order":
        print(f"| Order {card['units']} {card['item']} from Supplier {card['supplier']}, "
              f"{card['slot']} of {card['delivery_date']}")
        print("| " + ", ".join(f"{cafe} {units}" for cafe, units in json.loads(card["quantities"]).items()))
    else:
        print(f"| Move {card['units']} {card['item']} from {card['from_cafe']} to {card['to_cafe']}")
    print(f"| Cost ${card['cost']:.2f}. Risk: {card['main_risk']}")
    for reason in json.loads(card["reasons"]):
        print(f"| Reason: {reason}")
    for assumption in json.loads(assumptions):
        print(f"| Assumption: {assumption}")
    print("+---")

    answer = ""
    # Keep asking until the answer is clear. Nothing is approved by accident.
    while answer not in ("a", "r"):
        answer = input("Type a to approve or r to reject: ").strip().lower()
    decide = manager.approve if answer == "a" else manager.reject
    saved = decide(DB, card["plan_id"])
    print("Saved." if saved["ok"] else f"Not saved: {saved['reason']}")
    return card["plan_id"]


def print_facts():
    """What really happened, from the store. Compare it with what the agent said."""
    conn = store.open_store(DB)
    orders = conn.execute("SELECT * FROM orders").fetchall()
    conn.close()
    print("\nIN THE STORE:", "" if orders else "no orders were placed")
    for order in orders:
        print(f"  {order['order_id']}: {order['units']} {order['item']} from {order['supplier']}, "
              f"${order['cost']:.2f}, {order['status']}, arrives {order['delivery_at']}")


if __name__ == "__main__":
    main()
