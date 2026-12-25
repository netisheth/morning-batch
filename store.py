"""The shared store (SQLite) and the simulated clock.

Times are text like "2026-01-05 18:30", so comparing them as text also
compares them in time order. Nothing here reads the real clock.
"""
import json
import sqlite3
from datetime import datetime, timedelta

import data
import settings

SCHEMA = """
CREATE TABLE clock (now TEXT);
CREATE TABLE items (item TEXT PRIMARY KEY, price REAL, base_cost REAL,
                    shelf_life INTEGER, share_after_10am REAL);
CREATE TABLE demand (item TEXT, cafe TEXT, low REAL, expected REAL, high REAL);
CREATE TABLE rest_of_day (date TEXT, cafe TEXT, item TEXT,
                          low REAL, expected REAL, high REAL);
CREATE TABLE suppliers (supplier TEXT PRIMARY KEY, minimum INTEGER, fee REAL,
                        cutoff TEXT, morning_time TEXT, midday_cutoff TEXT,
                        midday_time TEXT, cancel_chance REAL);
CREATE TABLE prices (supplier TEXT, item TEXT, price REAL);
CREATE TABLE stock (cafe TEXT, item TEXT, units INTEGER, expires_on TEXT,
                    PRIMARY KEY (cafe, item, expires_on));
CREATE TABLE sales (date TEXT, cafe TEXT, item TEXT,
                    opening INTEGER, received INTEGER, sold INTEGER);
CREATE TABLE scripted_cancels (at TEXT, supplier TEXT);

CREATE TABLE supplier_requests (supplier TEXT, item TEXT, quantity INTEGER,
                    delivery_date TEXT, slot TEXT, asked_at TEXT, reply TEXT);
CREATE TABLE waivers (waiver_id TEXT PRIMARY KEY, supplier TEXT, item TEXT,
                    quantity INTEGER, delivery_date TEXT, slot TEXT,
                    surcharge REAL, expires_at TEXT);
CREATE TABLE forecasts (forecast_id TEXT PRIMARY KEY, item TEXT, date TEXT,
                    time_window TEXT, demand TEXT, adjustments TEXT);
CREATE TABLE plans (plan_id TEXT PRIMARY KEY, kind TEXT, item TEXT,
                    delivery_date TEXT, units INTEGER, quantities TEXT,
                    supplier TEXT, slot TEXT, surcharge REAL,
                    replaces_order_id TEXT, from_cafe TEXT, to_cafe TEXT,
                    cost REAL, cancel_risk REAL, gain_if_all_sold REAL,
                    main_risk TEXT, assumptions TEXT);
CREATE TABLE approval_requests (plan_id TEXT PRIMARY KEY, reasons TEXT,
                    assumptions TEXT, asked_at TEXT, reply_by TEXT);
CREATE TABLE approvals (plan_id TEXT PRIMARY KEY, decision TEXT,
                    decided_at TEXT, expires_at TEXT);
-- UNIQUE plan_id: even a bug in our own checks cannot place a plan twice.
CREATE TABLE orders (order_id TEXT PRIMARY KEY, plan_id TEXT UNIQUE, item TEXT,
                    supplier TEXT, slot TEXT, delivery_date TEXT, delivery_at TEXT,
                    units INTEGER, quantities TEXT, cost REAL, status TEXT,
                    replaces_order_id TEXT, placed_at TEXT);
CREATE TABLE transfers (transfer_id TEXT PRIMARY KEY, plan_id TEXT UNIQUE,
                    item TEXT, from_cafe TEXT, to_cafe TEXT, units INTEGER,
                    cost REAL, date TEXT, moved_at TEXT);
CREATE TABLE tool_log (at TEXT, tool TEXT, arguments TEXT, result TEXT);
"""


# ---------- Connections ----------

def open_store(db_path):
    """Full access. For the clock, the manager and tests. Never for a tool."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row   # rows can be read by column name
    conn.isolation_level = None      # we write BEGIN and COMMIT ourselves
    return conn


def open_store_for_tool(db_path, writable_tables):
    """Limited access: SQLite itself refuses anything not allowed here.

    A tool can read the store and write only to its own tables. No tool lists
    "approvals", so no tool can approve a plan, even through a bug.
    """
    conn = open_store(db_path)
    reading = (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_TRANSACTION)
    writing = (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)

    def allow(action, table, column, database, trigger):
        if action in reading:
            return sqlite3.SQLITE_OK
        # The future is hidden: a tool must not see a cancellation coming.
        if action == sqlite3.SQLITE_READ and table != "scripted_cancels":
            return sqlite3.SQLITE_OK
        if action in writing and table in writable_tables:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(allow)
    return conn


# ---------- Small helpers ----------

def insert(conn, table, row):
    """Insert a dict. Table and column names come from our code, never from input."""
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", list(row.values()))


def next_id(conn, table, prefix):
    """P1, P2, ... The prefix stops anyone mixing up a plan and a forecast."""
    count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return f"{prefix}{count + 1}"


def add_minutes(time, minutes):
    moved = datetime.strptime(time, "%Y-%m-%d %H:%M") + timedelta(minutes=minutes)
    return moved.strftime("%Y-%m-%d %H:%M")


def add_days(date, days):
    moved = datetime.strptime(date, "%Y-%m-%d") + timedelta(days=days)
    return moved.strftime("%Y-%m-%d")


# ---------- Starting a world ----------

def reset_store(db_path, scenario_name):
    """Wipe the store and load the base world plus one scenario."""
    scenario = data.SCENARIOS[scenario_name]
    conn = open_store(db_path)
    for table in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        conn.execute(f"DROP TABLE {table['name']}")
    conn.executescript(SCHEMA)

    conn.execute("INSERT INTO clock VALUES (?)", [scenario["start"]])
    for item, values in data.ITEMS.items():
        conn.execute("INSERT INTO items VALUES (?,?,?,?,?)", (item, *values))
    for item, by_cafe in data.DEMAND.items():
        for cafe, (low, expected, high) in zip(data.CAFES, by_cafe):
            conn.execute("INSERT INTO demand VALUES (?,?,?,?,?)", (item, cafe, low, expected, high))
    for supplier, terms in data.SUPPLIERS.items():
        conn.execute("INSERT INTO suppliers VALUES (?,?,?,?,?,?,?,?)", (supplier, *terms))
    for supplier, prices in data.PRICES.items():
        for item, price in prices.items():
            conn.execute("INSERT INTO prices VALUES (?,?,?)", (supplier, item, price))

    conn.executemany("INSERT INTO stock VALUES (?,?,?,?)", scenario.get("stock", []))
    conn.executemany("INSERT INTO sales VALUES (?,?,?,?,?,?)", scenario.get("sales", []))
    conn.executemany("INSERT INTO rest_of_day VALUES (?,?,?,?,?,?)", scenario.get("rest_of_day", []))
    conn.executemany("INSERT INTO scripted_cancels VALUES (?,?)", scenario.get("cancels", []))
    conn.close()


# ---------- Clock ----------

def get_now(conn):
    return conn.execute("SELECT now FROM clock").fetchone()["now"]


def get_today(conn):
    return get_now(conn)[:10]


def advance_clock(db_path, new_time):
    """Move time forward and play out what happens on the way, in order."""
    conn = open_store(db_path)
    now = get_now(conn)
    if new_time <= now:
        raise ValueError(f"The clock only moves forward: it is already {now}")
    conn.execute("BEGIN IMMEDIATE")
    cancels = conn.execute("SELECT * FROM scripted_cancels WHERE at > ? AND at <= ? ORDER BY at",
                           [now, new_time]).fetchall()
    for cancel in cancels:
        deliver_due_orders(conn, cancel["at"])   # what already arrived cannot be canceled
        conn.execute("UPDATE orders SET status = 'canceled' WHERE supplier = ? AND status = 'open'",
                     [cancel["supplier"]])
    deliver_due_orders(conn, new_time)
    conn.execute("UPDATE clock SET now = ?", [new_time])
    conn.execute("COMMIT")
    conn.close()


def deliver_due_orders(conn, time):
    due = conn.execute("SELECT * FROM orders WHERE status = 'open' AND delivery_at <= ?",
                       [time]).fetchall()
    for order in due:
        shelf_life = conn.execute("SELECT shelf_life FROM items WHERE item = ?",
                                  [order["item"]]).fetchone()["shelf_life"]
        # A shelf life of 1 day means it can be sold only on the day it arrives.
        expires_on = add_days(order["delivery_date"], shelf_life - 1)
        for cafe, units in json.loads(order["quantities"]).items():
            add_stock(conn, cafe, order["item"], units, expires_on)
        conn.execute("UPDATE orders SET status = 'delivered' WHERE order_id = ?", [order["order_id"]])


# ---------- Stock ----------

def add_stock(conn, cafe, item, units, expires_on):
    conn.execute("""INSERT INTO stock (cafe, item, units, expires_on) VALUES (?,?,?,?)
                    ON CONFLICT (cafe, item, expires_on) DO UPDATE SET units = units + excluded.units""",
                 [cafe, item, units, expires_on])


def read_stock(conn, cafe, item, date):
    """Stock that can still be sold on `date`, and how far to trust the number.

    flag is "counted", "estimated" (worked out from sales) or "missing".
    """
    batches = [dict(row) for row in conn.execute(
        """SELECT units, expires_on FROM stock WHERE cafe = ? AND item = ? AND expires_on >= ?
           ORDER BY expires_on""", [cafe, item, date])]
    result = {"cafe": cafe, "item": item, "batches": batches}
    if all(batch["units"] is not None for batch in batches):
        return {**result, "flag": "counted", "units": sum(batch["units"] for batch in batches)}

    sales = conn.execute("SELECT * FROM sales WHERE cafe = ? AND item = ? ORDER BY date DESC LIMIT 1",
                         [cafe, item]).fetchone()
    if sales is None:
        return {**result, "flag": "missing", "units": None}
    estimate = sales["opening"] + sales["received"] - sales["sold"]
    plan_on = max(0, estimate - settings.UNRECORDED_WASTE)
    return {**result, "flag": "estimated", "units": plan_on, "estimate": estimate,
            "note": f"{cafe} {item} was not counted. Estimate {estimate} (opened with "
                    f"{sales['opening']}, received {sales['received']}, sold {sales['sold']}); "
                    f"planning on {plan_on} to allow for unrecorded waste."}


def units_on_the_way(conn, cafe, item, date):
    """Already ordered for that day but not delivered, so we never order it twice."""
    orders = conn.execute("""SELECT quantities FROM orders
                             WHERE item = ? AND delivery_date = ? AND status = 'open'""", [item, date])
    return sum(json.loads(order["quantities"]).get(cafe, 0) for order in orders)
