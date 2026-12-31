"""Command line: fanout-check "SELECT ..." --db shop.db

Exit codes: 0 nothing found, 1 a total is inflated, 2 could not check.
"""

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from fanout_check.checker import check

GROUPS_SHOWN = 20


def connect(database):
    """Open the database read-only. Returns (connection, dialect)."""
    if database.startswith(("postgresql://", "postgres://")):
        import psycopg  # only needed for PostgreSQL

        connection = psycopg.connect(database)
        connection.read_only = True
        return connection, "postgres"
    # mode=ro also stops a mistyped path from creating an empty database.
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True), "sqlite"


def show(value):
    if value is None:
        return "NULL"
    return f"{value:.12g}" if isinstance(value, float) else str(value)


def comparison(rows):
    """Line up (name, reported, de-duplicated) rows as a small text table."""
    table = [("", "reported", "de-duplicated")]
    table += [(name, show(a), show(b)) for name, a, b in rows]
    widths = [max(len(row[i]) for row in table) for i in range(3)]
    return [f"  {name:<{widths[0]}}  {a:>{widths[1]}}  {b:>{widths[2]}}" for name, a, b in table]


def report(totals):
    if not totals:
        return "OK       nothing to check: no SUM, COUNT or AVG that a join could inflate."
    lines = []
    for total in totals:
        if not total.inflated:
            lines.append(f"OK       {total.label}: each row of {total.table} is counted once")
            continue
        lines.append(
            f"FINDING  {total.label}: {total.repeated_rows} row(s) of {total.table} "
            f"counted more than once, multiplied by {', '.join(total.multiplied_by)}"
        )
        rows = [
            (", ".join(map(show, key)), reported, deduplicated)
            for key, reported, deduplicated in total.groups
            if reported != deduplicated
        ]
        hidden = len(rows) - GROUPS_SHOWN
        rows = rows[:GROUPS_SHOWN] + [("all rows", total.reported, total.deduplicated)]
        lines += comparison(rows)
        if total.reported == total.deduplicated:
            lines.append("  (the totals happen to match today, but rows are still copied)")
        if hidden > 0:
            lines.append(f"  ({hidden} more groups differ)")
    if not any(total.inflated for total in totals):
        lines.append("This holds for the data in the database now.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="fanout-check",
        description="Check whether a join double-counts a SUM, COUNT or AVG.",
        epilog="Exit codes: 0 nothing found, 1 finding, 2 could not check.",
    )
    parser.add_argument("query", help="a SELECT statement, or - to read it from stdin")
    parser.add_argument("--db", required=True, help="SQLite file or postgresql:// URL")
    args = parser.parse_args(argv)

    try:
        sql = sys.stdin.read() if args.query == "-" else args.query
        connection, dialect = connect(args.db)
        with closing(connection):
            totals = check(sql, connection, dialect)
    except Exception as error:  # a crash must never look like exit 0 or exit 1
        print(f"COULD NOT CHECK: {error}", file=sys.stderr)
        return 2
    print(report(totals))
    return 1 if any(total.inflated for total in totals) else 0
