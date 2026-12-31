"""The sample shop used by the app, the README and the tests.

Run `python -m fanout_check.sample shop.db` to write it to a file.
"""

import sqlite3
import sys
from contextlib import closing

SHOP = """
CREATE TABLE orders (id INTEGER PRIMARY KEY, region TEXT, amount INTEGER);
CREATE TABLE shipments (
    id INTEGER PRIMARY KEY, order_id INTEGER, carrier TEXT, fee INTEGER);
CREATE TABLE payments (id INTEGER PRIMARY KEY, order_id INTEGER, paid INTEGER);

-- Orders 3 and 4 look the same but are two real orders.
INSERT INTO orders VALUES
    (1, 'North', 100), (2, 'North', 200), (3, 'South', 50), (4, 'South', 50);

-- Order 1 was sent in two parcels. Order 4 has not shipped.
-- Shipment 5 was never linked to an order.
INSERT INTO shipments VALUES
    (1, 1, 'DHL', 5), (2, 1, 'UPS', 7), (3, 2, 'DHL', 6),
    (4, 3, 'UPS', 4), (5, NULL, 'DHL', 3);

-- Order 1 was paid in two instalments.
INSERT INTO payments VALUES (1, 1, 60), (2, 1, 40), (3, 2, 200), (4, 3, 50);
"""

EXAMPLES = {
    "Revenue joined to shipments": (
        "SELECT SUM(o.amount) AS revenue\nFROM orders o\nJOIN shipments s ON s.order_id = o.id"
    ),
    "Revenue by region": (
        "SELECT o.region, SUM(o.amount) AS revenue\n"
        "FROM orders o\n"
        "LEFT JOIN shipments s ON s.order_id = o.id\n"
        "GROUP BY o.region"
    ),
    "Two joins at once": (
        "SELECT SUM(s.fee) AS fees, SUM(p.paid) AS paid\n"
        "FROM orders o\n"
        "JOIN shipments s ON s.order_id = o.id\n"
        "JOIN payments p ON p.order_id = o.id"
    ),
    "A join that is safe": (
        "SELECT SUM(s.fee) AS fees\nFROM shipments s\nJOIN orders o ON o.id = s.order_id"
    ),
}
# The same questions, asked so that the join cannot copy a row.
FIXES = {
    "Revenue joined to shipments": (
        "SELECT SUM(o.amount) AS revenue\n"
        "FROM orders o\n"
        "JOIN (SELECT order_id FROM shipments GROUP BY order_id) s\n"
        "  ON s.order_id = o.id"
    ),
    "Revenue by region": (
        "SELECT o.region, SUM(o.amount) AS revenue\n"
        "FROM orders o\n"
        "LEFT JOIN (\n"
        "  SELECT order_id, COUNT(*) AS parcels FROM shipments GROUP BY order_id\n"
        ") s ON s.order_id = o.id\n"
        "GROUP BY o.region"
    ),
    "Two joins at once": (
        "WITH parcels AS (\n"
        "  SELECT order_id, SUM(fee) AS fees FROM shipments GROUP BY order_id),\n"
        "instalments AS (\n"
        "  SELECT order_id, SUM(paid) AS paid FROM payments GROUP BY order_id)\n"
        "SELECT SUM(s.fees) AS fees, SUM(p.paid) AS paid\n"
        "FROM orders o\n"
        "JOIN parcels s ON s.order_id = o.id\n"
        "JOIN instalments p ON p.order_id = o.id"
    ),
}

# What the sample database may do once it is loaded: read, and nothing else.
ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}


def authorize(action, first, *_):
    if action in ALLOWED:
        return sqlite3.SQLITE_OK
    # The checker asks SQLite which tables and columns exist.
    if action == sqlite3.SQLITE_PRAGMA and first in ("table_list", "table_xinfo"):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def sample_db(max_steps=2_000):
    """A fresh in-memory shop that refuses writes and stops runaway queries."""
    connection = sqlite3.connect(":memory:")
    connection.executescript(SHOP)
    connection.execute("PRAGMA query_only = ON")
    connection.set_authorizer(authorize)
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 100_000)  # no huge strings
    steps = iter(range(max_steps))
    # Called every 1000 SQLite instructions; returning True stops the query.
    connection.set_progress_handler(lambda: next(steps, None) is None, 1000)
    return connection


if __name__ == "__main__":
    with closing(sqlite3.connect(sys.argv[1])) as database:
        database.executescript(SHOP)
    print(f"wrote {sys.argv[1]}")
