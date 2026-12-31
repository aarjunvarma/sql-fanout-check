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

## Subqueries

A subquery has no `rowid`. So the tool only accepts subqueries whose rows are all
different by construction, and uses the grouped columns as the identifier. For the
fixed version of the query:

```sql
SELECT SUM(x.fees) FROM orders o
JOIN (SELECT order_id, SUM(fee) AS fees FROM shipments GROUP BY order_id) x
  ON x.order_id = o.id
```

it runs two measurements, the inside first:

```sql
SELECT order_id, shipments.rowid, fee FROM shipments  -- is a shipment added twice?
SELECT o.rowid, x.order_id, x.fees FROM orders o JOIN (...) x ON x.order_id = o.id
```

Both must be clean. The first means every shipment is in at most one total. The second
means every total is added at most once. Together: every shipment is counted at most
once. The same argument repeats for any depth of nesting.

A column that is not a `SUM` or `COUNT` has no such guarantee. In
`SELECT s.id, o.amount ... GROUP BY s.id, o.amount`, each result row is different, yet
order 1's amount appears in two of them. That is why adding it up is refused.

## The files

| File | Job |
|------|-----|
| `fanout_check/checker.py` | All the logic |
| `fanout_check/cli.py` | Command line: open the database, print, choose the exit code |
| `fanout_check/sample.py` | The sample shop and its safety guard |
| `app.py` | Web page |

## `checker.py`

### `Unsupported`, `Table`, `Total`

`Unsupported` is the error for "I cannot check this". `Table` is one item in `FROM` or
`JOIN`, real table or subquery: its name, alias, columns and the columns that identify
a row. A subquery also has `totals` (the columns that may be added up) and `tainted`
(something inside it double-counts). `Total` is one result: both numbers, how many rows
were copied and by which tables. `Total.inflated` is true when at least one row was
copied.

### `check(sql, connection, dialect, max_rows)`

The main function:

1. `parse` the SQL and refuse unsupported shapes.
2. Run `EXPLAIN` on the query. The database checks it (unknown columns, typos)
   without running it.
3. Handle each `WITH` query with `subquery`, in order.
4. `scan` the main query.

It holds three small inner functions that share the results:

- `run` hides the difference between `sqlite3` and `psycopg`. For PostgreSQL,
  `prepare=True` uses a protocol that accepts only one statement per call.
- `scan` checks one `SELECT`: `cut` its text, `read_tables`, `check_filter_names`,
  `find_totals`, then `read_rows` and `measure`.
- `subquery` calls `scan` on a subquery, then `output_of`. It marks the subquery
  `tainted` if anything inside it was inflated. `scan` calls it for each subquery it
  meets, so nesting works by recursion.

### `read_rows(...)`

Counts the joined rows (and stops if there are too many), then runs one query that
returns, per joined row: the group, every table's row identifier and every value being
added. The `WITH` queries are put back in front so their names still work. If it gets a
different number of lines than the count, it refuses.

### `fold(identifier, dialect)`

Lower-cases a name the way the database would. PostgreSQL keeps the case of a quoted
name.

### `parse(sql, dialect)` and `check_clauses(select)`

Uses `sqlglot` to turn text into a tree of nodes. It requires exactly one `SELECT`,
allows other `SELECT`s only in `FROM`, `JOIN` and `WITH`, and rejects what the
measurement cannot handle. A `WITH` query may not use its own name or a later one,
because SQLite and PostgreSQL read that differently. `check_clauses` runs on every
`SELECT`. An `Anonymous` node is a function `sqlglot` does not recognise. It could be a
custom aggregate, so it is refused in the places an aggregate can appear.

### `cut(sql, dialect)`, `inner_queries(sql, dialect)` and `take(...)`

`cut` returns the text of each `SELECT` item, the text from `FROM` to the end of
`WHERE`, and the text of each `GROUP BY` item. It walks the tokens (words and symbols),
tracking bracket depth, so a comma inside `round(x, 2)` does not split an item.
`inner_queries` collects the text of each `(SELECT ...)`. `take` hands the next one
over only if parsing it again gives the same tree as the node it should belong to.

Why not regenerate SQL from the tree? `sqlglot` can change it: for SQLite it writes
`CAST(a AS NUMERIC)` back as `CAST(a AS REAL)`, which behaves differently. Reusing
your words means the measured join is the one you wrote.

### `read_tables(...)` and `look_up(...)`

`read_tables` goes through `FROM` and `JOIN`. A subquery is checked on the spot, a
`WITH` name reuses the result from step 3, and anything else is a real table, which
`look_up` asks the database about:

- SQLite: `rowid`. If a table has its own column called `rowid`, it uses `_rowid_`.
- PostgreSQL: `ctid` (the row's physical position) plus `tableoid` (which table it is
  stored in). Two partitions of one table can both have a row at the same `ctid`.

Views have no stable row identifier, so they are refused.

### `output_of(...)` and `group_key(...)`

`output_of` decides whether a subquery is acceptable and what identifies its rows: the
grouped columns, nothing at all (a single row), or every column (`DISTINCT`). Telling
rows apart wrongly could only merge two of them, which raises a false alarm, never a
false "clean". `group_key` finds the output column for each `GROUP BY` expression and
refuses if it was not selected.

### `selected_item(...)` and `check_filter_names(...)`

`selected_item` resolves `GROUP BY 1` and `GROUP BY alias`. After `SELECT *` a number
cannot be mapped to the text, so it is refused.

`check_filter_names` refuses a name in `WHERE` or `ON` that is not a column. SQLite
accepts a `SELECT` alias there, and reads an unknown `"name"` as text. The measuring
query has no aliases, so it could filter different rows.

### `find_totals(query, tables, dialect)`

Goes through every aggregate in the query:

- `MIN`, `MAX`, `COUNT(DISTINCT)`: skipped, copies cannot change them.
- `SUM(DISTINCT)`, `AVG(DISTINCT)`: refused. They remove equal *values*, so two real
  orders of 50 would become one.
- `COUNT(*)`: allowed with one table (nothing to copy), refused on a join.
- Otherwise the content must be simple maths on columns of one table. It only looks at
the aggregates of the current `SELECT`. On a subquery it allows its `SUM` and `COUNT`
columns, and leaves out totals built on a `tainted` one, because their right value is
unknown.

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

The text to select so that each joined line can be put in its group.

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

`SHOP` is the SQL for the sample data, `EXAMPLES` the queries offered in the app and
`FIXES` the fixed version of each one that double-counts. `sample_db` builds it in memory, then locks it:
`query_only` blocks writes, `authorize` denies every action except reading and the two
schema look-ups the checker needs (so `ATTACH` and changing settings are refused), a
length limit blocks giant strings, and a progress handler stops a query that runs too
long.

## `app.py`

A Streamlit script runs top to bottom on every interaction. `run_query` runs `check`
on a new sample database, and only if that succeeds runs the query itself. The page
shows the two numbers side by side, then the chosen example next to its fix.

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
Get the "many" table down to one row per key first, then join. Or use `EXISTS` when
the join is only there to filter:

```sql
SELECT SUM(o.amount) FROM orders o
WHERE EXISTS (SELECT 1 FROM shipments s WHERE s.order_id = o.id)
```

This tool can check the first fix, but refuses `EXISTS`.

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
`EXISTS` and `IN` in `WHERE`, the other common fix. They cannot copy rows, but the
tool would have to prove that for each form before accepting it.
