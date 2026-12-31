import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from streamlit.testing.v1 import AppTest

from fanout_check.cli import main
from fanout_check.sample import SHOP, sample_db

APP = str(Path(__file__).parent.parent / "app.py")
FAN_OUT = "SELECT SUM(o.amount) FROM orders o JOIN shipments s ON s.order_id = o.id"
CLEAN = "SELECT SUM(amount) FROM orders"
POSTGRES_URL = os.environ.get("FANOUT_TEST_PG")


def run(*arguments):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(arguments))
    return code, out.getvalue(), err.getvalue()


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.db = str(self.folder / "my shop #1.db")  # awkward name on purpose
        connection = sqlite3.connect(self.db)
        connection.executescript(SHOP)
        connection.close()

    def test_exit_0_when_nothing_is_found(self):
        code, out, _ = run(CLEAN, "--db", self.db)
        self.assertEqual(code, 0)
        self.assertIn("OK", out)

    def test_exit_1_with_both_numbers_on_a_finding(self):
        code, out, _ = run(FAN_OUT, "--db", self.db)
        self.assertEqual(code, 1)
        self.assertIn("FINDING  SUM(o.amount)", out)
        self.assertRegex(out, r"all rows\s+450\s+350")

    def test_says_so_when_copied_rows_leave_the_total_unchanged(self):
        code, out, _ = run(
            "SELECT AVG(o.amount) FROM orders o JOIN shipments s "
            "ON s.order_id = o.id WHERE o.id = 1",
            "--db",
            self.db,
        )
        self.assertEqual(code, 1)
        self.assertIn("happen to match", out)

    def test_exit_2_when_it_cannot_check(self):
        missing = str(self.folder / "typo.db")
        for query, database in (
            ("SELECT COUNT(*) FROM orders JOIN shipments ON 1", self.db),
            ("DELETE FROM orders", self.db),
            ("not sql at all (", self.db),
            (CLEAN, missing),
        ):
            with self.subTest(query=query, database=database):
                code, out, err = run(query, "--db", database)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("COULD NOT CHECK", err)
        self.assertFalse(Path(missing).exists())  # a typo must not create a database

    def test_a_crash_is_exit_2(self):
        with mock.patch("fanout_check.cli.check", side_effect=RecursionError("boom")):
            self.assertEqual(run(CLEAN, "--db", self.db)[0], 2)

    def test_query_from_stdin(self):
        with mock.patch("sys.stdin", io.StringIO(FAN_OUT + ";\n-- end of file\n")):
            self.assertEqual(run("-", "--db", self.db)[0], 1)

    @unittest.skipUnless(POSTGRES_URL, "set FANOUT_TEST_PG to run the PostgreSQL tests")
    def test_postgres_url(self):
        code, out, _ = run("SELECT COUNT(relname) FROM pg_catalog.pg_class", "--db", POSTGRES_URL)
        self.assertEqual(code, 0)
        self.assertIn("COUNT(relname)", out)


class SampleDatabaseTests(unittest.TestCase):
    def database(self, **options):
        db = sample_db(**options)
        self.addCleanup(db.close)
        return db

    def test_refuses_everything_but_reading(self):
        db = self.database()
        for sql in (
            "DELETE FROM orders",
            "INSERT INTO orders VALUES (9, 'x', 1)",
            "CREATE TABLE t (x)",
            "ATTACH DATABASE ':memory:' AS other",
            "PRAGMA query_only = OFF",
            "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x FROM n) SELECT x FROM n",
        ):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                db.execute(sql)

    def test_stops_a_runaway_query(self):
        tables = ", ".join(f"orders t{i}" for i in range(12))  # 4**12 rows
        with self.assertRaises(sqlite3.OperationalError):
            self.database().execute(f"SELECT COUNT(t0.id) FROM {tables}").fetchall()


class AppTests(unittest.TestCase):
    def open_app(self, query=None):
        app = AppTest.from_file(APP, default_timeout=30).run()
        if query is not None:
            app.text_area[0].set_value(query).run()
        self.assertFalse(app.exception)
        return app

    def test_shows_wrong_total_beside_right_total(self):
        app = self.open_app()
        self.assertEqual([m.value for m in app.metric], ["450", "350"])
        self.assertEqual(len(app.error), 1)

    def test_every_example_can_be_checked(self):
        app = self.open_app()
        for name in app.selectbox[0].options:
            with self.subTest(example=name):
                app.selectbox[0].set_value(name).run()
                self.assertFalse(app.exception)
                self.assertFalse(app.warning)
                self.assertTrue(app.metric)

    def test_shows_wrong_beside_fixed(self):
        app = self.open_app()
        answers = [list(frame.value.iloc[0]) for frame in app.dataframe[1:3]]
        self.assertEqual(answers, [["450"], ["350"]])
        verdicts = [m.value for m in app.markdown if "is counted" in m.value]
        self.assertEqual(
            verdicts,
            [":red[A row is counted more than once.]", ":green[Every row is counted once.]"],
        )

    def test_checks_a_with_query(self):
        app = self.open_app(
            "WITH f AS (SELECT order_id, SUM(fee) AS fees FROM shipments GROUP BY order_id) "
            "SELECT SUM(f.fees) FROM orders o JOIN f ON f.order_id = o.id"
        )
        self.assertFalse(app.warning)
        self.assertFalse(app.error)
        self.assertEqual([m.value for m in app.metric], ["25", "25", "22", "22"])

    def test_columns_with_the_same_name_are_all_shown(self):
        app = self.open_app("SELECT o.id, s.id FROM orders o JOIN shipments s ON s.order_id = o.id")
        self.assertEqual(list(app.dataframe[0].value.columns), ["id (1)", "id (2)"])

    def test_clean_query(self):
        app = self.open_app(CLEAN)
        self.assertEqual([m.value for m in app.metric], ["400", "400"])
        self.assertFalse(app.error)

    def test_refuses_what_it_cannot_check(self):
        for query in (
            "DELETE FROM orders",
            "SELECT 1; SELECT 2",
            "SELECT COUNT(*) FROM orders JOIN shipments ON 1",
            "SELECT SUM(a.amount) FROM " + ", ".join(f"orders {c}" for c in "abcdefg"),
            "SELECT SUM(t0.amount) FROM " + ", ".join(f"orders t{i}" for i in range(12)),
        ):
            with self.subTest(query=query):
                app = self.open_app(query)
                self.assertTrue(app.warning)
                self.assertFalse(app.metric)
                self.assertFalse(app.success)


if __name__ == "__main__":
    unittest.main()
