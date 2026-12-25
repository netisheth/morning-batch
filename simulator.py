"""Supplier simulator. The PRIVATE rules live here and nowhere else.

Only the ask_supplier tool may import this file. A test checks that.
"""
import store
from planner import published_delivery

OFFER_MINUTES = 60          # how long an accepted offer stands

A_SMALLEST_EXCEPTION = 40   # A bends its minimum of 60 down to here...
A_SURCHARGE = 10            # ...for this extra charge...
A_ASK_BEFORE = "19:30"      # ...if asked before this time
B_EARLIEST_SAME_DAY = "10:00"
B_ASK_BEFORE = "08:00"      # our reading of "early the same morning"
C_SMALLEST = 30
D_REPLY_MINUTES = 60
D_ASK_BY = "18:30"


def reply_to(supplier, quantity, delivery_date, slot, first_asked_at, now):
    """Return the supplier's structured reply. Same question and time, same answer."""
    name = supplier["supplier"]
    _, order_by = published_delivery(supplier, delivery_date, slot)
    still_open = order_by is not None and now < order_by
    on_published_terms = still_open and quantity >= supplier["minimum"]

    def answer(status, surcharge=0, new_slot=slot):
        expires_at = store.add_minutes(now, OFFER_MINUTES)
        if order_by and now < order_by:
            expires_at = min(expires_at, order_by)
        return {"status": status, "quantity": quantity, "delivery_date": delivery_date,
                "slot": new_slot, "surcharge": surcharge, "expires_at": expires_at,
                "is_exception": status == "accept" and not on_published_terms}

    if name == "D":
        asked_too_late = first_asked_at[11:] > D_ASK_BY
        if asked_too_late or now < store.add_minutes(first_asked_at, D_REPLY_MINUTES):
            return {"status": "no_reply"}

    if on_published_terms:
        return answer("accept")

    if name == "A" and still_open and quantity >= A_SMALLEST_EXCEPTION:
        day_before = store.add_days(delivery_date, -1)
        if now < f"{day_before} {A_ASK_BEFORE}":
            return answer("accept", surcharge=A_SURCHARGE)

    if name == "B" and f"{delivery_date} 00:00" <= now < f"{delivery_date} {B_ASK_BEFORE}":
        if slot == "morning" or slot < B_EARLIEST_SAME_DAY:
            return answer("counteroffer", new_slot=B_EARLIEST_SAME_DAY)
        return answer("accept")

    if name == "C" and still_open and quantity >= C_SMALLEST:
        return answer("accept")

    return {"status": "decline"}
