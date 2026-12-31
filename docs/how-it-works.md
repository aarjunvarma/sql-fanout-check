# How it works

## The one idea

Every table row has a hidden identifier: `rowid` in SQLite, `ctid` in PostgreSQL. If
you select it through a join and the same identifier appears twice, the join copied
that row. So the tool does not guess from table definitions. It looks.

For this query:

```sql
SELECT SUM(o.amount) FROM orders o JOIN shipments s ON s.order_id = o.id
```

the tool runs this instead:

```sql
SELECT o.rowid, s.rowid, o.amount FROM orders o JOIN shipments s ON s.order_id = o.id
```

| o.rowid | s.rowid | o.amount |
|---------|---------|----------|
| 1       | 1       | 100      |
| 1       | 2       | 100      |
| 2       | 3       | 200      |
| 3       | 4       | 50       |

- Sum of every line: **450** (reported).
- Keep one line per `o.rowid`: 100 + 200 + 50 = **350** (de-duplicated).
- `o.rowid` 1 appears twice, and `s.rowid` differs between the copies, so
  `shipments` caused them.

## The files

| File | Job |
|------|-----|
| `fanout_check/checker.py` | All the logic |
| `fanout_check/cli.py` | Command line: open the database, print, choose the exit code |
| `fanout_check/sample.py` | The sample shop and its safety guard |
| `app.py` | Web page |

## `checker.py`

### `Unsupported`, `Table`, `Total`

`Unsupported` is the error for "I cannot check this". `Table` holds what is needed
about one table in the query: its name, its alias, its columns and the SQL that
identifies a row. `Total` is one result: both numbers, how many rows were copied and
by which tables. `Total.inflated` is true when at least one row was copied.

### `check(sql, connection, dialect, max_rows)`

The main function, in order:

1. `parse` the SQL and refuse unsupported shapes.
2. `cut` the original text into pieces.
3. Run `EXPLAIN` on the query. The database checks it (unknown columns, typos)
   without running it.
4. `read_tables` looks up each table in the database.
5. `find_totals` lists the `SUM`, `COUNT` and `AVG` to measure.
6. `group_columns` works out what to select for `GROUP BY`.
7. Count the joined rows and stop if there are too many.
8. Run one query that returns, per joined row: the group, every table's row
   identifier and every value being added.
9. `measure` each total.

`run` is a small inner function because `sqlite3` and `psycopg` are called slightly
differently. For PostgreSQL, `prepare=True` uses a protocol that accepts only one
statement per call.

### `parse(sql, dialect)`

Uses `sqlglot` to turn text into a tree of nodes. It requires exactly one `SELECT`,
then rejects the features the measurement cannot handle: a second `SELECT` anywhere
(subquery), `WITH`, window functions and so on. An `Anonymous` node is a function
`sqlglot` does not recognise. It could be a custom aggregate, so it is refused in the
places an aggregate can appear.

### `cut(sql, dialect)`

Returns the text of each `SELECT` item, the text from `FROM` to the end of `WHERE`, and
the text of each `GROUP BY` item. It walks the tokens (words and symbols), tracking
bracket depth, so a comma inside `round(x, 2)` does not split an item.

Why not regenerate SQL from the tree? `sqlglot` can change it: for SQLite it writes
`CAST(a AS NUMERIC)` back as `CAST(a AS REAL)`, which behaves differently. Reusing
your words means the measured join is the one you wrote.

### `read_tables(query, run, dialect)`

For each table in `FROM` and `JOIN`, it asks the database whether it is a real table,
which columns it has and how to identify a row.

- SQLite: `rowid`. If a table has its own column called `rowid`, it uses `_rowid_`.
- PostgreSQL: `ctid` (the row's physical position) plus `tableoid` (which table it is
  stored in). Two partitions of one table can both have a row at the same `ctid`.

Views have no stable row identifier, so they are refused.

### `find_totals(query, tables, dialect)`

Goes through every aggregate in the query:

- `MIN`, `MAX`, `COUNT(DISTINCT)`: skipped, copies cannot change them.
- `SUM(DISTINCT)`, `AVG(DISTINCT)`: refused. They remove equal *values*, so two real
  orders of 50 would become one.
- `COUNT(*)`: allowed with one table (nothing to copy), refused on a join.
- Otherwise the content must be simple maths on columns of one table.

It returns tuples such as `("SUM", "o", "o.amount")`.

### `is_simple(node)`

A short recursive check: a column, a number, or `+ - * / %` and brackets built from
those. All of these give `NULL` when a column is `NULL`. That matters for `LEFT JOIN`:
a row with no match adds nothing. `COALESCE(s.fee, 0)` would break that rule, so it is
refused.

### `owner(column, tables)`

Finds the table a column belongs to: by its prefix (`o.amount`), or, without one, by
looking for the only table that has a column of that name.

### `group_columns(query, tables, select_items, group_items)`

`GROUP BY` may name a column, a position (`GROUP BY 1`) or an alias. This returns the
real expression to select in each case.

### `add_up(func, values)`

`SUM`, `COUNT` or `AVG` in Python, ignoring `NULL` as SQL does. `math.fsum` avoids
piling up rounding errors with decimals stored as floating point. Text in a numeric
column is refused, because SQLite would silently treat it as 0.

### `measure(...)`

`copies` maps each row identifier of the summed table to the joined lines holding it.
Any entry with more than one line is a copied row. A table "caused" the copies if its
own identifier differs between them. The reported figure uses every line; the
de-duplicated one takes the first line of each entry. The same is done inside each
group, using `dict(pairs)` to keep one value per row identifier.

## `cli.py`

- `connect` opens SQLite with `mode=ro` (read-only, and a mistyped path does not create
  an empty file), or PostgreSQL with `read_only = True`.
- `show` prints `None` as `NULL` and trims floating-point noise.
- `comparison` lines up the columns.
- `report` turns the results into text.
- `main` returns 0, 1 or 2. It catches every exception and returns 2, because Python's
  default exit code for a crash is 1, which would look like a finding.

`__main__.py` makes `python -m fanout_check` work.

## `sample.py`

`SHOP` is the SQL for the sample data. `sample_db` builds it in memory, then locks it:
`query_only` blocks writes, `authorize` denies every action except reading and the two
schema look-ups the checker needs (so `ATTACH` and changing settings are refused), a
length limit blocks giant strings, and a progress handler stops a query that runs too
long.

## `app.py`

A Streamlit script runs top to bottom on every interaction. It reads the query, runs
`check` on a new sample database, and only if that succeeds runs the query itself to
show what it returns. Then it draws the two numbers side by side.

## Tests and tooling

- `tests/test_checker.py`: the `Cases` class holds tests run against both SQLite and
  PostgreSQL.
- `tests/test_cli_and_app.py`: exit codes, the database guard, and the web app driven
  by Streamlit's `AppTest`.
- `.github/workflows/ci.yml`: lint and tests on Python 3.11 and 3.13 with a PostgreSQL
  server, plus a build of the dev container.
- `.devcontainer/devcontainer.json`: what Codespaces builds.

## Interview questions

**What is fan-out?**
A one-to-many join repeats the row on the "one" side once per match. Adding a column
from that side then counts it several times.

**How would you fix a fanned-out query?**
Total the "many" table first, one row per key, then join. Or use `EXISTS` when the
join is only there to filter:

```sql
SELECT SUM(o.amount) FROM orders o
WHERE EXISTS (SELECT 1 FROM shipments s WHERE s.order_id = o.id)
```

Note that this tool refuses subqueries, so it cannot check the fixed query.

**Why not `SUM(DISTINCT amount)`?**
It removes repeated values, not repeated rows. Two different orders of 50 become one.

**Why compare row identifiers and not the rows' contents?**
Two rows can hold identical data and both be real.

**Why not read primary and foreign keys?**
They may be missing or incomplete. They also say what *can* happen, while the data says
what *does*. The cost: the answer only holds for today's data. Declaration-based tools
such as `sqlsure` catch the risk before any row shows it.

**What is a chasm trap?**
Two one-to-many joins from the same table (shipments and payments for one order).
Each multiplies the other, so both totals are inflated.

**What happens with `NULL` join keys?**
`NULL = NULL` is not true, so those rows never match. In a `LEFT JOIN` the row is kept
with `NULL`s on the other side, which `SUM`, `COUNT` and `AVG` ignore.

**Can it say "clean" when the total is wrong?**
It only says a row was not counted twice. A wrong join condition, bad data or a missing
filter can still give a wrong number. Unsupported queries exit 2, never 0.

**Is `ctid` safe? It can change.**
It can change after an update or a `VACUUM FULL`, but the tool only compares `ctid`s
returned by a single query, which sees one snapshot.

**Does it scale?**
No further than memory allows: all joined rows are loaded into Python, with a cap. A
larger version would do the comparison in the database with
`GROUP BY` on the row identifier.

**What would you add next?**
Subqueries and CTEs, so that the usual fix can be checked.
