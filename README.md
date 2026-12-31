# sql-fanout-check

Checks the real rows in your database for totals that a SQL join has double-counted.

**[Live app](https://sql-fanout-check.streamlit.app)**: try it on a small sample shop.

## The problem

A shop has four orders worth 400 in total. Order 1 was sent in two parcels.

| orders.id | region | amount |     | shipments.id | order_id |
|-----------|--------|--------|-----|--------------|----------|
| 1         | North  | 100    |     | 1            | 1        |
| 2         | North  | 200    |     | 2            | 1        |
| 3         | South  | 50     |     | 3            | 2        |
| 4         | South  | 50     |     | 4            | 3        |
|           |        |        |     | 5            | NULL     |

This query asks for the revenue of shipped orders. Orders 1, 2 and 3 have shipped, so
the answer is 350:

```sql
SELECT SUM(o.amount) FROM orders o JOIN shipments s ON s.order_id = o.id;
```

It returns **450**. The join produces one row per parcel, so order 1 is added twice.
There is no error and no warning. This is called *fan-out*.

```
$ fanout-check "SELECT SUM(o.amount) FROM orders o JOIN shipments s ON s.order_id = o.id" --db shop.db
FINDING  SUM(o.amount): 1 row(s) of orders counted more than once, multiplied by shipments (s)
            reported  de-duplicated
  all rows       450            350
```

With `GROUP BY` you also see which groups are wrong (here with a `LEFT JOIN`, so
unshipped order 4 is included):

```
$ fanout-check "SELECT o.region, SUM(o.amount) FROM orders o LEFT JOIN shipments s ON s.order_id = o.id GROUP BY o.region" --db shop.db
FINDING  SUM(o.amount): 1 row(s) of orders counted more than once, multiplied by shipments (s)
            reported  de-duplicated
  North          400            300
  all rows       500            400
```

## Checking the fix

The usual fix is to get down to one row per order before joining. Subqueries in `FROM`
and `JOIN`, and the same written with `WITH`, are checked too:

```
$ fanout-check "SELECT SUM(o.amount) FROM orders o JOIN (SELECT order_id FROM shipments GROUP BY order_id) s ON s.order_id = o.id" --db shop.db
OK       SUM(o.amount): each row of orders is counted once
This holds for the data in the database now.
```

A join *inside* a subquery that copies rows is reported, with the subquery's name:

```
$ fanout-check "SELECT SUM(x.total) FROM (SELECT o.region, SUM(o.amount) AS total FROM orders o JOIN shipments s ON s.order_id = o.id GROUP BY o.region) x" --db shop.db
FINDING  SUM(o.amount) in x: 1 row(s) of orders counted more than once, multiplied by shipments (s)
            reported  de-duplicated
  North          400            300
  all rows       450            350
```

The outer `SUM(x.total)` is not listed: its right value is unknown until `x` is fixed.

## How it works

It takes your own `FROM ... WHERE` text and selects, for every joined row, the hidden
row identifier of each table (`rowid` in SQLite, `tableoid` and `ctid` in PostgreSQL).
If one row of `orders` appears twice, the join copied it. The tool then adds up the
column both ways: over all joined rows, and with each row once.

Rows are told apart by identity, not by value, so two real orders that look the same
are still counted twice. Each subquery is checked on its own first, and its rows are
told apart by the columns it groups by. More detail:
[docs/how-it-works.md](docs/how-it-works.md).

## Run it

**In GitHub Codespaces:** choose *Code → Codespaces → Create codespace*. The dev
container installs everything and starts the web app on port 8501.

**On your machine** (Python 3.11 or newer):

```bash
pip install -r requirements.txt -e .
```

Make the sample shop and check a query against it:

```bash
python -m fanout_check.sample shop.db
```

```bash
fanout-check "SELECT SUM(o.amount) FROM orders o JOIN shipments s ON s.order_id = o.id" --db shop.db
```

Pass `-` instead of the query to read it from standard input. For PostgreSQL, give a
URL; keep the password in the `PGPASSWORD` environment variable, not in the URL:

```bash
fanout-check - --db postgresql://user@localhost:5432/mydb < query.sql
```

The database is opened read-only. For a database that matters, also use a user that
can only read.

The web app shows the wrong total beside the right one for a query you can edit, and
each double-counted example beside a fixed version. It runs on a built-in sample shop,
accepts a single `SELECT` (with or without `WITH`), and cannot write:

```bash
streamlit run app.py
```

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Nothing found |
| 1 | At least one total counts a row more than once |
| 2 | Could not check. This is **not** a pass. |

## What it checks

`SUM`, `COUNT` and `AVG` over the columns of one table, with `+ - * / %` if you like
(`SUM(l.quantity * l.price)` is fine when both columns are in `l`). Joins of any kind
the database accepts, including comma joins, self-joins, composite keys and several
fan-out joins at once, with `WHERE` and `GROUP BY`.

`MIN`, `MAX` and `COUNT(DISTINCT ...)` are not affected by copies and are skipped.

Subqueries in `FROM` or `JOIN`, and `WITH` queries, when their rows are different from
each other by construction:

- `GROUP BY`, with every grouped column also in the `SELECT` list,
- an aggregate without `GROUP BY` (one row), or
- `SELECT DISTINCT`.

From outside, you may add up a subquery's `SUM` and `COUNT` columns. Every computed
column needs a name (`AS`).

## What it refuses (exit 2)

- Anything that is not one `SELECT` (with or without `WITH`)
- Subqueries in `WHERE` (`IN`, `EXISTS`), in the `SELECT` list or anywhere else that
  is not `FROM`, `JOIN` or `WITH`
- Subqueries that only filter or rename, such as `(SELECT * FROM orders WHERE ...)`
- Adding up any other column of a subquery, including its `MIN`, `MAX`, `AVG`,
  `COUNT(DISTINCT)` and grouped columns, because their values can repeat
- `UNION`, window functions, `FILTER`, `ROLLUP`, `WITH RECURSIVE`, a `WITH` inside a
  subquery, column lists such as `WITH x(a, b)`, and a `WITH` name that is also the
  name of a table it reads
- `COUNT(*)` or `SUM(1)` on a join: they do not say which table you are counting.
  Write `COUNT(orders.id)`
- `SUM(DISTINCT ...)`, and `CASE`, `COALESCE`, `CAST` or any function inside
  `SUM`, `COUNT` or `AVG`
- One aggregate that mixes tables, such as `SUM(items.quantity * products.price)`
- Other aggregates, and functions it does not know in `SELECT`, `HAVING` or `ORDER BY`
- A name in `WHERE` or `ON` that is not a column, such as a `SELECT` alias or text in
  double quotes; and `GROUP BY 2` after `SELECT *`
- Views, SQLite virtual and `WITHOUT ROWID` tables, table functions, nested joins
  in brackets
- Joins that return more than 1,000,000 rows (10,000 in the web app)

## Limits

- **It judges today's data.** A query that passes now can double-count tomorrow, when
  a second parcel is recorded.
- **Intentional repeats are reported too.** `SUM(products.price)` over order lines
  adds a price once per line, which may be exactly what you want. The tool sees the
  product row counted twice and reports it.
- **A row in two groups is a finding,** even if each group is right on its own,
  because the groups then add up to more than the total.
- **It does not know whether a join is correct.** A join on the wrong column that
  copies no rows passes.
- **It cannot see duplicates already in a table.** A row loaded twice is two rows.
- **`HAVING` and `LIMIT` are not applied** when measuring, in subqueries too, so
  groups your query hides are still checked.
- **Every `WITH` query is checked,** including one the main query never reads.
- **The numbers are the bare aggregates.** For `ROUND(SUM(x) / 100, 2)` it shows
  `SUM(x)`.
- **Per-group figures group by exact value.** With a case-insensitive column, `a` and
  `A` are listed separately although your database would merge them.

Tested with SQLite and PostgreSQL 16.

## Related work

[`sqlsure`](https://pypi.org/project/sqlsure/) already detects fan-out. It checks a
query against relationships you declare (dbt tests, keys or a JSON model) without
connecting to a database, covers more kinds of mistake, and reads more query shapes.
If you have those declarations, use it.

This tool asks a different question: *with the rows in this database now, is this total
inflated, and by how much?* It needs no declarations, but it needs the data, and it
refuses many query shapes. (This description is based on `sqlsure` 0.1.1.)

## Development

```bash
python -m unittest
```

```bash
ruff check . && ruff format --check .
```

The PostgreSQL tests are skipped unless `FANOUT_TEST_PG` holds a connection URL to a
throwaway database. They drop and recreate a schema called `fanout` in it, and
everything inside it.

## Licence

[MIT](LICENSE)
