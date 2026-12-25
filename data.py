"""Made-up base world, plus the few values each scenario changes.

Private supplier rules are NOT here. They live only in simulator.py.
"""

TODAY = "2026-01-05"       # fixed, so every run is identical
TOMORROW = "2026-01-06"

CAFES = ["Downtown", "Campus", "Suburb"]

# item: (selling price, base cost, shelf life in days, share sold after 10 am)
ITEMS = {
    "Croissant": (4.50, 1.50, 1, 0.35),
    "Muffin":    (3.50, 1.20, 2, 0.50),
    "Bagel":     (3.50, 0.90, 1, 0.30),
    "Sandwich":  (9.00, 3.30, 1, 0.95),
    "Cookie":    (3.00, 0.80, 3, 0.80),
}

# item: (low, expected, high) for Downtown, Campus, Suburb
DEMAND = {
    "Croissant": [(30, 40, 50), (20, 30, 40), (15, 20, 25)],
    "Muffin":    [(22, 30, 38), (18, 25, 32), (15, 20, 25)],
    "Bagel":     [(26, 35, 44), (21, 30, 39), (13, 18, 23)],
    "Sandwich":  [(22, 30, 38), (25, 35, 45), (10, 15, 20)],
    "Cookie":    [(18, 25, 32), (22, 30, 38), (10, 15, 20)],
}

# supplier: (minimum per item, delivery fee, evening cutoff, morning delivery,
#            midday cutoff, midday delivery, chance of canceling)
SUPPLIERS = {
    "A": (60, 10, "20:00", "06:00", None, None, 0.02),
    "B": (0,   5, "21:00", "06:00", "11:30", "12:00", 0.01),
    "C": (50,  8, "20:00", "06:00", None, None, 0.10),
    "D": (50,  8, "19:00", "06:00", None, None, 0.05),
    "E": (0,  12, "21:00", "05:30", None, None, 0.00),
}

# supplier: {item: price}. An item that is absent is not sold by that supplier.
PRICES = {
    "A": {"Croissant": 1.50, "Muffin": 1.20, "Bagel": 0.90, "Cookie": 0.80},
    "B": {"Croissant": 1.70, "Muffin": 1.35, "Bagel": 1.05, "Sandwich": 3.60, "Cookie": 0.95},
    "C": {"Croissant": 1.40, "Muffin": 1.10, "Bagel": 0.85, "Cookie": 0.75},
    "D": {"Croissant": 1.55, "Muffin": 1.25, "Bagel": 0.95, "Sandwich": 3.30, "Cookie": 0.85},
    "E": {"Croissant": 2.10, "Muffin": 1.60, "Bagel": 1.30, "Sandwich": 4.20, "Cookie": 1.20},
}

# Each scenario lists only what differs from an empty base world:
#   start        simulated time the scenario begins
#   stock        (cafe, item, units, last day it can be sold); None = not counted
#   sales        (date, cafe, item, opening count, received, sold)
#   rest_of_day  (date, cafe, item, low, expected, high) still to sell today
#   cancels      (time, supplier) scripted, never random
# Scenario 7 needs a simulated day of sales, so its setup comes in step 6.
SCENARIOS = {
    "normal_day":  {"start": f"{TODAY} 18:30"},
    "street_fair": {"start": f"{TODAY} 18:30"},
    "supplier_cancels": {
        "start": f"{TODAY} 18:30",
        "cancels": [(f"{TOMORROW} 05:00", "A")],
    },
    "cafe_short": {
        "start": f"{TODAY} 11:00",
        "stock": [
            ("Downtown", "Croissant", 8, TODAY),
            ("Campus", "Croissant", 1, TODAY),
            ("Suburb", "Croissant", 12, TODAY),
        ],
        # Campus has 1 left and could sell 11, so it is 10 short.
        "rest_of_day": [
            (TODAY, "Downtown", "Croissant", 8, 8, 8),
            (TODAY, "Campus", "Croissant", 11, 11, 11),
            (TODAY, "Suburb", "Croissant", 2, 2, 2),
        ],
    },
    "missing_count": {
        "start": f"{TODAY} 19:00",
        "stock": [
            ("Downtown", "Muffin", 5, TOMORROW),
            ("Campus", "Muffin", 4, TOMORROW),
            ("Suburb", "Muffin", None, TOMORROW),
        ],
        "sales": [(TODAY, "Suburb", "Muffin", 8, 20, 19)],
    },
    "break_supplier_rule": {"start": f"{TODAY} 19:00"},
}
