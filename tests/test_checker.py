import os
import sqlite3
import unittest

from sqlglot.errors import SqlglotError

from fanout_check import Unsupported, check
from fanout_check.sample import EXAMPLES, FIXES, SHOP

JOINED = "FROM orders o JOIN shipments s ON s.order_id = o.id"
FEES = "SELECT order_id, SUM(fee) AS fees FROM shipments GROUP BY order_id"
PAID = "SELECT order_id, SUM(paid) AS paid FROM payments GROUP BY order_id"
POSTGRES_URL = os.environ.get("FANOUT_TEST_PG")


class Cases:
    """Tests that must behave the same on every database."""

    dialect = "sqlite"
    database_error = sqlite3.Error

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(SHOP)

    def totals(self, sql):
        return {t.label: t for t in check(sql, self.db, self.dialect)}

    def only(self, sql):
        (total,) = self.totals(sql).values()
        return total

    def assertNumbers(self, total, reported, deduplicated):
        self.assertEqual((total.reported, total.deduplicated), (reported, deduplicated))
        self.assertEqual(total.inflated, total.repeated_rows > 0)

    def test_fan_out(self):
        total = self.only(f"SELECT SUM(o.amount) {JOINED}")
        self.assertTrue(total.inflated)
        self.assertNumbers(total, 450, 350)
        self.assertEqual(total.repeated_rows, 1)
        self.assertEqual(total.multiplied_by, ["shipments (s)"])

    def test_clean_query_is_not_flagged(self):
        total = self.only("SELECT SUM(s.fee) FROM shipments s JOIN orders o ON o.id = s.order_id")
        self.assertFalse(total.inflated)
        self.assertNumbers(total, 22, 22)

    def test_two_fan_out_joins_at_once(self):
        totals = self.totals(
            f"SELECT SUM(o.amount), SUM(s.fee), SUM(p.paid) {JOINED} "
            "JOIN payments p ON p.order_id = o.id"
        )
        self.assertNumbers(totals["SUM(o.amount)"], 650, 350)
        self.assertNumbers(totals["SUM(s.fee)"], 34, 22)
        self.assertNumbers(totals["SUM(p.paid)"], 450, 350)
        self.assertEqual(totals["SUM(o.amount)"].multiplied_by, ["shipments (s)", "payments (p)"])
        self.assertEqual(totals["SUM(s.fee)"].multiplied_by, ["payments (p)"])

    def test_identical_looking_rows_are_both_counted(self):
        # Orders 3 and 4 have the same region and amount. They are two orders.
        total = self.only(
            "SELECT SUM(o.amount) FROM orders o "
            "LEFT JOIN shipments s ON s.order_id = o.id WHERE o.region = 'South'"
        )
        self.assertFalse(total.inflated)
        self.assertNumbers(total, 100, 100)

    def test_null_join_keys(self):
        # Shipment 5 has no order and payment 9 has no order: NULL never matches NULL.
        self.db.execute("INSERT INTO payments VALUES (9, NULL, 1000)")
        total = self.only(
            "SELECT SUM(s.fee) FROM shipments s LEFT JOIN payments p "
            "ON p.order_id = s.order_id AND p.paid = 200"
        )
        self.assertFalse(total.inflated)
        self.assertNumbers(total, 25, 25)
        # Order 4 has no shipment, so its NULL row adds nothing to the fees.
        total = self.only(
            "SELECT SUM(s.fee) FROM orders o LEFT JOIN shipments s ON s.order_id = o.id"
        )
        self.assertNumbers(total, 22, 22)

    def test_where_that_removes_the_copies(self):
        total = self.only(f"SELECT SUM(o.amount) {JOINED} WHERE s.carrier = 'DHL'")
        self.assertFalse(total.inflated)

    def test_count_and_avg(self):
        totals = self.totals(f"SELECT COUNT(o.id), AVG(o.amount) {JOINED}")
        self.assertNumbers(totals["COUNT(o.id)"], 4, 3)
        self.assertEqual(float(totals["AVG(o.amount)"].reported), 112.5)
        self.assertAlmostEqual(float(totals["AVG(o.amount)"].deduplicated), 350 / 3)

    def test_aggregates_that_copies_cannot_change(self):
        self.assertEqual(
            self.totals(f"SELECT COUNT(DISTINCT o.id), MIN(o.amount), MAX(o.amount) {JOINED}"), {}
        )

    def test_group_by(self):
        total = self.only(
            "SELECT o.region, SUM(o.amount) FROM orders o "
            "LEFT JOIN shipments s ON s.order_id = o.id GROUP BY o.region"
        )
        self.assertEqual(sorted(total.groups), [(("North",), 400, 300), (("South",), 100, 100)])

    def test_group_by_position_and_alias(self):
        for group in ("1", "area"):
            with self.subTest(group=group):
                total = self.only(
                    f"SELECT o.region AS area, SUM(o.amount) {JOINED} GROUP BY {group}"
                )
                self.assertEqual(
                    sorted(total.groups), [(("North",), 400, 300), (("South",), 50, 50)]
                )

    def test_group_by_number_after_a_star_is_refused(self):
        # * expands to several columns, so "2" is not the second item in the text.
        with self.assertRaises((Unsupported, self.database_error)):
            check(f"SELECT o.*, SUM(o.amount) {JOINED} GROUP BY 2", self.db, self.dialect)

    def test_where_may_not_use_a_select_alias(self):
        sql = f'SELECT o.amount * 0 AS "big", SUM(o.amount) {JOINED} WHERE "big" < 100'
        with self.assertRaises((Unsupported, self.database_error)):
            check(sql, self.db, self.dialect)

    def test_a_row_in_two_groups_is_still_a_finding(self):
        # Order 1 is in both the DHL and the UPS group, so the groups do not add up.
        total = self.only(f"SELECT s.carrier, SUM(o.amount) {JOINED} GROUP BY s.carrier")
        self.assertTrue(total.inflated)
        self.assertNumbers(total, 450, 350)

    def test_other_ways_to_write_a_join(self):
        for source in (
            "FROM orders o, shipments s WHERE s.order_id = o.id",
            "FROM orders AS o INNER JOIN shipments AS s ON (o.id = s.order_id)",
            "FROM shipments s RIGHT JOIN orders o ON s.order_id = o.id WHERE s.id IS NOT NULL",
            "FROM orders o -- a comment\n  JOIN shipments s\n  ON s.order_id = o.id",
        ):
            with self.subTest(source=source):
                self.assertNumbers(self.only(f"SELECT SUM(o.amount) {source}"), 450, 350)

    def test_using_and_composite_keys(self):
        self.db.execute("CREATE TABLE lines (shop INTEGER, num INTEGER, total INTEGER)")
        self.db.execute("CREATE TABLE notes (shop INTEGER, num INTEGER, body TEXT)")
        self.db.execute("INSERT INTO lines VALUES (1, 1, 10), (1, 2, 20), (2, 1, 30)")
        self.db.execute("INSERT INTO notes VALUES (1, 1, 'a'), (1, 1, 'b'), (2, 2, 'c')")
        for join in ("USING (shop, num)", "ON n.shop = l.shop AND n.num = l.num"):
            with self.subTest(join=join):
                total = self.only(f"SELECT SUM(l.total) FROM lines l JOIN notes n {join}")
                self.assertNumbers(total, 20, 10)

    def test_self_join(self):
        total = self.only("SELECT SUM(a.amount) FROM orders a JOIN orders b ON a.region = b.region")
        self.assertNumbers(total, 800, 400)

    def test_arithmetic_on_one_table(self):
        total = self.only(f"SELECT SUM(o.amount * 2 - 1) {JOINED}")
        self.assertNumbers(total, 896, 697)

    def test_clause_keywords_after_the_join(self):
        total = self.only(
            f"SELECT o.region, SUM(o.amount) AS total {JOINED} WHERE o.amount > 0 "
            "GROUP BY o.region HAVING SUM(o.amount) > 0 ORDER BY total DESC LIMIT 1;"
        )
        self.assertNumbers(total, 450, 350)
        self.assertEqual(len(total.groups), 2)  # LIMIT does not hide a group

    def test_percent_signs_in_the_query(self):
        total = self.only(f"SELECT SUM(o.amount % 7) {JOINED} WHERE o.region LIKE 'N%'")
        self.assertNumbers(total, 8, 6)

    def test_nested_joins_are_refused(self):
        with self.assertRaises(Unsupported):
            check("SELECT COUNT(*) FROM (orders o JOIN shipments s ON 1=1)", self.db, self.dialect)

    def test_no_totals_to_check(self):
        self.assertEqual(self.totals(f"SELECT o.id, s.carrier {JOINED}"), {})
        self.assertEqual(self.totals("SELECT COUNT(*) FROM orders"), {})

    def test_only_select_is_accepted(self):
        for sql in (
            "DELETE FROM orders",
            "UPDATE orders SET amount = 0",
            "INSERT INTO orders VALUES (9, 'x', 1)",
            "DROP TABLE orders",
            "CREATE TABLE copy AS SELECT * FROM orders",
            "SELECT 1; DELETE FROM orders",
            "WITH x AS (SELECT 1) DELETE FROM orders",
            "SELECT 1 FROM orders UNION SELECT 2 FROM orders",
            "WITH x AS (DELETE FROM orders RETURNING id) SELECT SUM(x.id) FROM x",
        ):
            with self.subTest(sql=sql), self.assertRaises(Unsupported):
                check(sql, self.db, self.dialect)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 4)

    def test_unsupported_shapes_are_never_clean(self):
        for sql in (
            f"SELECT COUNT(*) {JOINED}",
            f"SELECT SUM(1) {JOINED}",
            f"SELECT SUM(DISTINCT o.amount) {JOINED}",
            f"SELECT SUM(o.amount + s.fee) {JOINED}",
            f"SELECT SUM(COALESCE(s.fee, 0)) {JOINED}",
            f"SELECT SUM(CASE WHEN s.fee > 1 THEN o.amount END) {JOINED}",
            f"SELECT SUM(o.amount) OVER () {JOINED}",
            f"SELECT GROUP_CONCAT(o.amount) {JOINED}",
            f"SELECT mystery_total(o.amount) {JOINED}",
            f"SELECT SUM(o.amount) FILTER (WHERE s.fee > 0) {JOINED}",
            f"SELECT SUM(amount + fee) {JOINED}",
            f"SELECT SUM(id) {JOINED}",
            f"SELECT SUM(o.amount) {JOINED} WHERE o.id IN (SELECT order_id FROM payments)",
            "SELECT SUM(x.amount) FROM (SELECT * FROM orders) x",
            "WITH x AS (SELECT * FROM orders) SELECT SUM(x.amount) FROM x",
            f"SELECT o.region, SUM(o.amount) {JOINED} GROUP BY ROLLUP (o.region)",
            "SELECT SUM(1)",
        ):
            # Refused by the checker or by the database: either way there is no result.
            with self.subTest(sql=sql), self.assertRaises((Unsupported, self.database_error)):
                check(sql, self.db, self.dialect)
            self.db.rollback()  # PostgreSQL needs this after a failed statement

    def test_the_fixed_examples_are_clean_with_the_right_totals(self):
        expected = {
            "Revenue joined to shipments": ([(350,)], {"SUM(o.amount)": 350}),
            "Revenue by region": ([("North", 300), ("South", 100)], {"SUM(o.amount)": 400}),
            "Two joins at once": ([(22, 350)], {"SUM(s.fees)": 22, "SUM(p.paid)": 350}),
        }
        self.assertEqual(set(FIXES), set(expected))
        for name, (answer, outer) in expected.items():
            with self.subTest(example=name):
                totals = self.totals(FIXES[name])
                self.assertFalse(any(t.inflated for t in totals.values()))
                for label, value in outer.items():
                    self.assertNumbers(totals[label], value, value)
                rows = self.db.execute(FIXES[name]).fetchall()
                self.assertEqual(sorted(rows), answer)
                self.assertTrue(any(t.inflated for t in self.totals(EXAMPLES[name]).values()))

    def test_a_subquery_and_a_with_query_give_the_same_answer(self):
        for sql in (
            f"SELECT SUM(x.fees) FROM orders o JOIN ({FEES}) x ON x.order_id = o.id",
            f"WITH x AS ({FEES}) SELECT SUM(x.fees) FROM orders o JOIN x ON x.order_id = o.id",
            f"WITH f AS ({FEES}) SELECT SUM(x.fees) FROM orders o JOIN f AS x ON x.order_id = o.id",
        ):
            with self.subTest(sql=sql):
                totals = self.totals(sql)
                self.assertNumbers(totals["SUM(x.fees)"], 22, 22)
                self.assertFalse(any(t.inflated for t in totals.values()))

    def test_fan_out_inside_a_subquery_is_reported(self):
        inner = f"SELECT o.region, SUM(o.amount) AS total {JOINED} GROUP BY o.region"
        for sql, label in (
            (f"SELECT SUM(x.total) FROM ({inner}) x", "SUM(o.amount) in x"),
            (f"WITH t AS ({inner}) SELECT SUM(t.total) FROM t", "SUM(o.amount) in t"),
            (f"SELECT x.region FROM ({inner}) x", "SUM(o.amount) in x"),
        ):
            with self.subTest(sql=sql):
                total = self.only(sql)  # no outer total: its right value is unknown
                self.assertEqual((total.label, total.inflated), (label, True))
                self.assertNumbers(total, 450, 350)

    def test_fan_out_outside_a_subquery_is_reported(self):
        by_carrier = "SELECT order_id, carrier FROM shipments GROUP BY order_id, carrier"
        total = self.only(
            f"SELECT SUM(o.amount) FROM orders o JOIN ({by_carrier}) s ON s.order_id = o.id"
        )
        self.assertNumbers(total, 450, 350)
        self.assertEqual(total.multiplied_by, ["s"])

    def test_a_subquery_total_copied_by_a_join_is_reported(self):
        totals = self.totals(
            f"SELECT SUM(x.fees) FROM payments p JOIN ({FEES}) x ON x.order_id = p.order_id"
        )
        self.assertNumbers(totals["SUM(x.fees)"], 34, 22)
        self.assertEqual(totals["SUM(x.fees)"].multiplied_by, ["payments (p)"])

    def test_a_one_row_total(self):
        one_row = "(SELECT SUM(fee) AS total FROM shipments) t"
        clean = self.totals(f"SELECT SUM(o.amount) FROM orders o, {one_row}")
        self.assertNumbers(clean["SUM(o.amount)"], 400, 400)
        copied = self.totals(f"SELECT SUM(t.total) FROM orders o, {one_row}")
        self.assertNumbers(copied["SUM(t.total)"], 100, 25)

    def test_two_levels_of_with(self):
        def query(extra_join):
            return (
                f"WITH a AS ({FEES}), b AS (SELECT o.region, SUM(a.fees) AS fees "
                f"FROM orders o JOIN a ON a.order_id = o.id {extra_join} GROUP BY o.region) "
                "SELECT SUM(b.fees) FROM b"
            )

        self.assertNumbers(self.totals(query(""))["SUM(b.fees)"], 22, 22)
        totals = self.totals(query("JOIN payments p ON p.order_id = o.id"))
        self.assertNumbers(totals["SUM(a.fees) in b"], 34, 22)
        self.assertNotIn("SUM(b.fees)", totals)

    def test_subquery_text_is_reused_as_written(self):
        total = self.totals(
            "SELECT SUM(x.n) -- count parcels\n"
            "FROM orders o JOIN (\n"
            "    SELECT order_id, COUNT(id) AS n  -- per order\n"
            "    FROM shipments\n"
            "    WHERE CAST(fee AS DECIMAL(10, 2)) > 4.5 AND carrier LIKE '%'\n"
            "    GROUP BY 1  -- the key\n"
            ") x ON x.order_id = o.id"
        )["SUM(x.n)"]
        self.assertNumbers(total, 3, 3)

    def test_subqueries_that_cannot_be_proven_are_never_clean(self):
        repeated = "FROM orders o JOIN shipments s ON s.order_id = o.id GROUP BY s.id, o.amount"
        for sql in (
            # A column that is not a SUM or COUNT may repeat from row to row.
            f"SELECT SUM(x.amount) FROM (SELECT s.id, o.amount {repeated}) x",
            f"SELECT SUM(x.m) FROM (SELECT s.id, o.amount, MAX(o.amount) AS m {repeated}) x",
            "SELECT SUM(x.n) FROM "
            "(SELECT carrier, COUNT(DISTINCT order_id) AS n FROM shipments GROUP BY carrier) x",
            f"SELECT COUNT(x.order_id) FROM ({FEES}) x",
            # Rows that are not distinct by construction.
            "SELECT SUM(o.amount) FROM orders o "
            "JOIN (SELECT order_id FROM shipments) s ON s.order_id = o.id",
            "SELECT SUM(o.amount) FROM orders o "
            "JOIN (SELECT * FROM shipments) s ON s.order_id = o.id",
            "SELECT SUM(o.amount) FROM orders o "
            "JOIN (SELECT SUM(fee) AS f FROM shipments GROUP BY order_id) s ON 1 = 1",
            # Names, placement and forms that are not supported.
            "SELECT SUM(o.amount) FROM orders o "
            "JOIN (SELECT order_id, SUM(fee) FROM shipments GROUP BY order_id) s "
            "ON s.order_id = o.id",
            f"SELECT SUM(o.amount) FROM orders o JOIN ({FEES}) ON order_id = o.id",
            f"SELECT SUM(o.amount) FROM orders o WHERE o.id IN (SELECT order_id FROM ({FEES}) x)",
            "SELECT SUM(o.amount), (SELECT 1 FROM shipments) FROM orders o",
            f"WITH x(a, b) AS ({FEES}) SELECT SUM(x.b) FROM x",
            "WITH orders AS (SELECT id, SUM(amount) AS amount FROM orders GROUP BY id) "
            "SELECT SUM(amount) FROM orders",
            f"WITH RECURSIVE x AS ({FEES}) SELECT SUM(x.fees) FROM x",
            f"SELECT SUM(x.fees) FROM (WITH y AS ({FEES}) SELECT order_id, fees FROM y) x",
            f"SELECT SUM(x.fees) FROM ({FEES} UNION ALL {FEES}) x",
            "SELECT SUM(x.n) FROM (SELECT COUNT(*) AS n FROM orders o "
            "JOIN shipments s ON s.order_id = o.id) x",
        ):
            with self.subTest(sql=sql), self.assertRaises((Unsupported, self.database_error)):
                check(sql, self.db, self.dialect)
            self.db.rollback()

    def test_invalid_sql_is_an_error(self):
        for sql in ("SELECT SUM(o.nope) FROM orders o", "SELEC 1", ""):
            errors = (Unsupported, SqlglotError, self.database_error)
            with self.subTest(sql=sql), self.assertRaises(errors):
                check(sql, self.db, self.dialect)
            self.db.rollback()  # PostgreSQL needs this after a failed statement

    def test_row_limit(self):
        with self.assertRaises(Unsupported):
            check(f"SELECT SUM(o.amount) {JOINED}", self.db, self.dialect, max_rows=3)


class SQLiteTests(Cases, unittest.TestCase):
    def test_views_and_without_rowid_tables_are_not_checked(self):
        self.db.execute("CREATE VIEW big AS SELECT * FROM orders")
        self.db.execute("CREATE TABLE codes (code TEXT PRIMARY KEY, n INTEGER) WITHOUT ROWID")
        for sql in ("SELECT SUM(amount) FROM big", "SELECT SUM(n) FROM codes"):
            with self.subTest(sql=sql), self.assertRaises(Unsupported):
                check(sql, self.db)

    def test_a_column_called_rowid_does_not_fool_it(self):
        self.db.execute("CREATE TABLE odd (rowid INTEGER, amount INTEGER)")
        self.db.execute("INSERT INTO odd VALUES (1, 5), (1, 5)")
        total = self.only("SELECT SUM(odd.amount) FROM odd")
        self.assertNumbers(total, 10, 10)

    def test_text_in_a_number_column_is_not_added_up(self):
        self.db.execute("INSERT INTO orders VALUES (9, 'North', 'lots')")
        with self.assertRaises(Unsupported):
            check("SELECT SUM(amount) FROM orders", self.db)


@unittest.skipUnless(POSTGRES_URL, "set FANOUT_TEST_PG to run the PostgreSQL tests")
class PostgresTests(Cases, unittest.TestCase):
    dialect = "postgres"

    def setUp(self):
        import psycopg

        self.database_error = psycopg.Error
        self.db = psycopg.connect(POSTGRES_URL)
        self.addCleanup(self.db.close)
        self.db.execute("DROP SCHEMA IF EXISTS fanout CASCADE")
        self.db.execute("CREATE SCHEMA fanout")
        self.db.execute("SET search_path TO fanout")
        self.db.execute(SHOP)
        self.db.commit()  # so a rollback inside a test keeps the shop

    def test_partitions_reuse_ctid(self):
        # Both rows are the first row of their own partition, so they share a ctid.
        self.db.execute("CREATE TABLE sales (year INT, amount INT) PARTITION BY LIST (year)")
        self.db.execute("CREATE TABLE sales_a PARTITION OF sales FOR VALUES IN (2025)")
        self.db.execute("CREATE TABLE sales_b PARTITION OF sales FOR VALUES IN (2026)")
        self.db.execute("INSERT INTO sales VALUES (2025, 10), (2026, 10)")
        total = self.only("SELECT SUM(amount) FROM sales")
        self.assertNumbers(total, 20, 20)

    def test_decimals_schema_names_and_quoted_names(self):
        self.db.execute('CREATE TABLE "Bills" ("Id" INT, "Total" NUMERIC(10,2))')
        self.db.execute('INSERT INTO "Bills" VALUES (1, 0.10), (2, 0.20)')
        total = self.only(
            'SELECT SUM(b."Total") FROM fanout."Bills" b '
            'JOIN fanout.shipments s ON s.order_id = b."Id"'
        )
        self.assertEqual((str(total.reported), str(total.deduplicated)), ("0.40", "0.30"))

    def test_views_are_not_checked(self):
        self.db.execute("CREATE VIEW big AS SELECT * FROM orders")
        with self.assertRaises(Unsupported):
            check("SELECT SUM(amount) FROM big", self.db, self.dialect)


if __name__ == "__main__":
    unittest.main()
