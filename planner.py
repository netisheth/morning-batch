"""The math. Pure functions: numbers in, numbers out, no store and no LLM."""
from statistics import NormalDist

import settings
import store


def target_stock(low, expected, high, price, base_cost):
    """How many units to have on hand, given uncertain demand.

    Running out loses the margin; a leftover loses the cost. The best stocking
    level is therefore the demand percentile (price - cost) / price.
    Base cost is used for every supplier, so quantity does not depend on who sells it.
    """
    percentile = (price - base_cost) / price
    normal = NormalDist()
    # low and high are the 10th and 90th percentiles; this turns the gap into a spread
    spread = (high - low) / (normal.inv_cdf(settings.HIGH_PERCENTILE)
                             - normal.inv_cdf(settings.LOW_PERCENTILE))
    return round(expected + normal.inv_cdf(percentile) * spread)


def split_total(total, weights):
    """Share a fixed total between cafes by weight, in whole units that add up."""
    exact = {cafe: total * weight / sum(weights.values()) for cafe, weight in weights.items()}
    shares = {cafe: int(value) for cafe, value in exact.items()}
    # Rounding down leaves a few units over; they go to the largest fractions.
    by_fraction = sorted(exact, key=lambda cafe: exact[cafe] - shares[cafe], reverse=True)
    for cafe in by_fraction[:total - sum(shares.values())]:
        shares[cafe] += 1
    return shares


def order_money(units, unit_price, fee, surcharge, cancel_chance, selling_price, base_cost):
    cost = units * unit_price + fee + surcharge
    return {
        "cost": round(cost, 2),
        "cancel_risk": round(cancel_chance * units * (selling_price - base_cost), 2),
        "gain_if_all_sold": round(units * selling_price - cost, 2),
    }


def transfer_money(units, selling_price):
    # The stock is already paid for, so the full selling price is recovered.
    # Avoided waste is the same units again, so it is not added as a second gain.
    return {
        "cost": settings.TRANSFER_COST,
        "cancel_risk": 0,
        "gain_if_all_sold": round(units * selling_price - settings.TRANSFER_COST, 2),
    }


def possible_transfers(spare, short):
    """Every (from, to, units) that moves spare stock to a cafe that is short."""
    return [(sender, receiver, min(spare[sender], short[receiver]))
            for sender in spare for receiver in short
            if sender != receiver and spare[sender] > 0 and short[receiver] > 0]


def published_delivery(supplier, delivery_date, slot):
    """(delivery time, order-by time) from published terms, or (None, None).

    slot is "morning", "midday" or a clock time such as "10:00". A clock time is
    never on published terms, so it always needs the supplier's agreement.
    """
    if slot == "morning":
        day_before = store.add_days(delivery_date, -1)
        return f"{delivery_date} {supplier['morning_time']}", f"{day_before} {supplier['cutoff']}"
    if slot == "midday" and supplier["midday_time"]:
        return f"{delivery_date} {supplier['midday_time']}", f"{delivery_date} {supplier['midday_cutoff']}"
    return None, None
