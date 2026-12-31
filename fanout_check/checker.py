"""Find SUM, COUNT and AVG totals that a join inflates, by measuring the rows."""

import math
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType as T

MAX_ROWS = 1_000_000

# Clauses that can follow FROM ... WHERE. The measurement stops before them.
LATER_CLAUSES = {T.HAVING, T.ORDER_BY, T.LIMIT, T.OFFSET, T.FETCH, T.WINDOW, T.SEMICOLON}

# The only things allowed inside SUM(...), COUNT(...) and AVG(...). All of them
# give NULL when a column is NULL, so an unmatched LEFT JOIN row adds nothing.
SIMPLE_MATH = (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Neg, exp.Paren)


class Unsupported(Exception):
    """The query cannot be checked. This must never be reported as clean."""


@dataclass
class Table:
    name: str  # real table name
    ref: str  # how the query refers to it (alias or name)
    columns: set  # lower-case column names
    row_id: list  # SQL expressions that identify one physical row


@dataclass
class Total:
    label: str  # for example SUM(o.amount)
    table: str  # the table whose values are added up
    multiplied_by: list  # the other tables that cause the copies
    repeated_rows: int  # rows of `table` counted more than once
    reported: object  # what the joined rows add up to
    deduplicated: object  # the same, counting each row once
    groups: list  # (group key, reported, deduplicated), only with GROUP BY

    @property
    def inflated(self):
        return self.repeated_rows > 0


def check(sql, connection, dialect="sqlite", max_rows=MAX_ROWS):
    """Return one Total per SUM, COUNT or AVG in the query.

    `connection` is a sqlite3 or psycopg 3 connection and `dialect` says which.
    Raises Unsupported, or a database or parser error, if it cannot check.
    """

    def run(statement, params=None):
        if dialect == "postgres":
            # prepare=True makes the server refuse two statements in one string.
            return connection.execute(statement, params, prepare=True).fetchall()
        return connection.execute(statement, params or ()).fetchall()

    query = parse(sql, dialect)
    select_items, from_where, group_items = cut(sql, dialect)
    if len(select_items) != len(query.selects):
        raise Unsupported("could not split the SELECT list")
    run("EXPLAIN " + sql)  # the database rejects invalid SQL without running it

    tables = read_tables(query, run, dialect)
    check_filter_names(query, tables)
    wanted = find_totals(query, tables, dialect)
    if not wanted:
        return []

    groups = group_columns(query, tables, select_items, group_items)
    row_ids = [f"{t.ref}.{column}" for t in tables.values() for column in t.row_id]
    values = [argument for _, _, argument in wanted]

    count = run(f"SELECT COUNT(*) {from_where}")[0][0]
    if count > max_rows:
        raise Unsupported(f"the join returns more than {max_rows:,} rows")
    records = run(f"SELECT {', '.join(groups + row_ids + values)} {from_where}")
    if len(records) != count:  # for example, an aggregate slipped into the measurement
        raise Unsupported("could not read one line per joined row")
    rows = []
    for record in records:
        record = list(record)
        key = tuple(record[: len(groups)])
        position = len(groups)
        ids = {}
        for alias, table in tables.items():
            ids[alias] = tuple(record[position : position + len(table.row_id)])
            position += len(table.row_id)
        rows.append((key, ids, record[position:]))

    return [
        measure(func, argument, alias, position, rows, tables, bool(groups))
        for position, (func, alias, argument) in enumerate(wanted)
    ]


def parse(sql, dialect):
    """Parse the SQL and refuse anything that is not one plain SELECT."""
    statements = [
        s for s in sqlglot.parse(sql, read=dialect) if s and not isinstance(s, exp.Semicolon)
    ]
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise Unsupported("only a single SELECT statement can be checked")
    query = statements[0]

    if len(list(query.find_all(exp.Select))) > 1:
        raise Unsupported("subqueries are not supported")
    for node, name in [
        (exp.With, "WITH (common table expressions)"),
        (exp.Window, "window functions (OVER)"),
        (exp.Filter, "FILTER"),
        (exp.Lateral, "LATERAL"),
        (exp.TableSample, "TABLESAMPLE"),
        (exp.Pivot, "PIVOT"),
    ]:
        if query.find(node):
            raise Unsupported(f"{name} is not supported")
    if query.args.get("into") or query.args.get("locks"):
        raise Unsupported("SELECT INTO and FOR UPDATE are not supported")
    if query.args.get("distinct") and query.args["distinct"].args.get("on"):
        raise Unsupported("DISTINCT ON is not supported")
    group = query.args.get("group")
    if group and any(value for key, value in group.args.items() if key != "expressions"):
        raise Unsupported("ROLLUP, CUBE and GROUPING SETS are not supported")
    if not query.args.get("from_"):
        raise Unsupported("the query has no FROM clause")

    # A function sqlglot does not know could be an aggregate we cannot check.
    for part in [*query.selects, query.args.get("having"), query.args.get("order")]:
        unknown = part and part.find(exp.Anonymous)
        if unknown:
            raise Unsupported(f"unknown function {unknown.name}() might be an aggregate")
    return query


def cut(sql, dialect):
    """Slice the user's own text into SELECT items, FROM..WHERE and GROUP BY items.

    Rebuilding SQL from the parse tree can change its meaning (sqlglot rewrites
    some CAST types, for example), so the measurement reuses the original words.
    """
    parts = {T.SELECT: [[]], T.FROM: [[]], T.GROUP_BY: [[]]}
    current, depth = None, 0
    for token in sqlglot.tokenize(sql, read=dialect):
        kind = token.token_type
        if depth == 0 and (kind in parts or kind in LATER_CLAUSES):
            current = kind
            if kind != T.FROM:  # keep the word FROM, drop the other keywords
                continue
        if depth == 0 and kind == T.COMMA and current in (T.SELECT, T.GROUP_BY):
            parts[current].append([])
        elif current in parts:
            parts[current][-1].append(token)
        depth += (kind in (T.L_PAREN, T.L_BRACKET)) - (kind in (T.R_PAREN, T.R_BRACKET))

    first = parts[T.SELECT][0]
    if first and first[0].token_type in (T.DISTINCT, T.ALL):
        del first[0]

    def text(items):
        return [sql[tokens[0].start : tokens[-1].end + 1] for tokens in items if tokens]

    from_where = text(parts[T.FROM])
    if not from_where:
        raise Unsupported("could not find the FROM clause")
    return text(parts[T.SELECT]), from_where[0], text(parts[T.GROUP_BY])


def read_tables(query, run, dialect):
    """Look up every table in FROM and JOIN. Returns {lower-case alias: Table}."""
    sources = [query.args["from_"].this] + [j.this for j in query.args.get("joins") or []]
    tables = {}
    for source in sources:
        if not isinstance(source, exp.Table) or not isinstance(source.this, exp.Identifier):
            raise Unsupported("FROM and JOIN must name tables directly")
        alias = source.args.get("alias")
        if alias and alias.args.get("columns"):
            raise Unsupported("renaming columns in a table alias is not supported")
        identifier = alias.this if alias else source.this
        if identifier.name.lower() in tables:
            raise Unsupported(f"two tables are both called {identifier.name}")

        if dialect == "postgres":
            name = ".".join(part.sql(dialect) for part in source.parts)
            found = run(
                "SELECT c.relkind, a.attname FROM pg_class c "
                "JOIN pg_attribute a ON a.attrelid = c.oid "
                "WHERE c.oid = to_regclass(%s) AND a.attnum > 0 AND NOT a.attisdropped",
                (name,),
            )
            # r = table, p = partitioned table, m = materialised view
            if not found or found[0][0] not in ("r", "p", "m"):
                raise Unsupported(f"{name} is not a table (views are not supported)")
            columns = {column.lower() for _, column in found}
            row_id = ["tableoid", "ctid"]  # ctid repeats across partitions
        else:
            found = run(
                "SELECT type, wr FROM pragma_table_list "
                "WHERE lower(name) = lower(?) AND schema = coalesce(?, schema)",
                (source.name, source.db or None),
            )
            if not found or found[0] != ("table", 0):
                raise Unsupported(
                    f"{source.name} is not an ordinary table "
                    "(views, virtual and WITHOUT ROWID tables are not supported)"
                )
            info = run("SELECT name FROM pragma_table_xinfo(?)", (source.name,))
            columns = {column.lower() for (column,) in info}
            hidden = [n for n in ("rowid", "_rowid_", "oid") if n not in columns]
            if not hidden:
                raise Unsupported(f"{source.name} hides SQLite's rowid")
            row_id = hidden[:1]

        tables[identifier.name.lower()] = Table(
            source.name, identifier.sql(dialect), columns, row_id
        )
    return tables


def check_filter_names(query, tables):
    """Every plain name in WHERE and ON must be a column.

    SQLite also lets them name a SELECT alias, and reads an unknown "name" in
    double quotes as text. The measurement has no aliases, so it could filter
    differently from the real query.
    """
    filters = [query.args.get("where")] + [j.args.get("on") for j in query.args.get("joins") or []]
    known = {"rowid", "_rowid_", "oid", "ctid", "tableoid"}.union(
        *(t.columns for t in tables.values())
    )
    for part in filter(None, filters):
        for column in part.find_all(exp.Column):
            if not column.table and column.name.lower() not in known:
                raise Unsupported(
                    f"{column.sql()} in WHERE or ON is not a column (use 'single quotes' for text)"
                )


def find_totals(query, tables, dialect):
    """List (function, table alias, argument SQL) for each total to measure."""
    wanted = []
    for node in query.find_all(exp.AggFunc):
        if isinstance(node, (exp.Min, exp.Max)):
            continue  # copies of a row never change a minimum or maximum
        if not isinstance(node, (exp.Sum, exp.Count, exp.Avg)):
            raise Unsupported(f"the aggregate {node.sql(dialect)} is not checked")
        argument = node.this
        if isinstance(argument, exp.Distinct):
            if isinstance(node, exp.Count):
                continue  # COUNT(DISTINCT x) ignores copies
            raise Unsupported(
                "SUM(DISTINCT) and AVG(DISTINCT) are not checked: "
                "they also drop different rows that share a value"
            )

        columns = list(argument.find_all(exp.Column)) if argument else []  # COUNT()
        if not columns:
            if len(tables) == 1:
                continue  # COUNT(*) on one table: there is no join to copy rows
            raise Unsupported(
                f"{node.sql(dialect)} counts joined rows without naming a table; "
                "count a column instead, such as COUNT(orders.id)"
            )
        if not is_simple(argument):
            raise Unsupported(
                f"{node.sql(dialect)}: only columns, numbers and + - * / % are supported"
            )
        aliases = {owner(column, tables) for column in columns}
        if len(aliases) > 1:
            raise Unsupported(f"{node.sql(dialect)} mixes columns from several tables")

        total = (node.sql_name(), aliases.pop(), argument.sql(dialect))
        if total not in wanted:
            wanted.append(total)
    return wanted


def is_simple(node):
    if isinstance(node, exp.Column):
        return isinstance(node.this, exp.Identifier)  # not o.*
    if isinstance(node, exp.Literal):
        return not node.is_string
    return isinstance(node, SIMPLE_MATH) and all(map(is_simple, node.iter_expressions()))


def owner(column, tables):
    """Which table alias does this column belong to?"""
    if column.table:
        matches = [alias for alias in tables if alias == column.table.lower()]
    else:
        matches = [a for a, t in tables.items() if column.name.lower() in t.columns]
    if len(matches) != 1:
        raise Unsupported(f"cannot tell which table {column.sql()} belongs to")
    return matches[0]


def group_columns(query, tables, select_items, group_items):
    """The SQL text to select so each joined row can be put in its group."""
    group = query.args.get("group")
    if not group:
        return []
    if len(group_items) != len(group.expressions):
        raise Unsupported("could not split the GROUP BY list")
    columns = []
    for node, text in zip(group.expressions, group_items, strict=True):
        if isinstance(node, exp.Literal) and node.is_int:  # GROUP BY 1
            if any(item.find(exp.Star) and not item.find(exp.AggFunc) for item in query.selects):
                raise Unsupported("GROUP BY a number after * is not supported")
            position = int(node.this) - 1
            if not 0 <= position < len(select_items):
                raise Unsupported(f"GROUP BY {node.this} is out of range")
            text = select_items[position]
        elif isinstance(node, exp.Column) and not node.table:  # GROUP BY an alias
            name = node.name.lower()
            if not any(name in t.columns for t in tables.values()):
                for item, item_text in zip(query.selects, select_items, strict=True):
                    if item.alias.lower() == name:
                        text = item_text
        columns.append(text)
    return columns


def add_up(func, values):
    """SUM, COUNT or AVG of a list, skipping NULLs as SQL does."""
    values = [v for v in values if v is not None]
    if func == "COUNT":
        return len(values)
    if not values:
        return None
    if not all(isinstance(v, (int, float, Decimal)) for v in values):
        raise Unsupported(f"{func} over values that are not numbers")
    total = math.fsum(values) if any(isinstance(v, float) for v in values) else sum(values)
    return total / len(values) if func == "AVG" else total


def measure(func, argument, alias, position, rows, tables, grouped):
    """Compare a total over all joined rows with one that counts each row once."""
    copies = defaultdict(list)  # row of the summed table -> joined rows holding it
    groups = defaultdict(list)  # group key -> (row, value) pairs
    for key, ids, values in rows:
        value = values[position]
        groups[key].append((ids[alias], value))
        if value is not None:
            copies[ids[alias]].append((ids, value))

    repeated = [joined for joined in copies.values() if len(joined) > 1]
    multiplied_by = [
        f"{t.name} ({t.ref})" if t.name != t.ref else t.name
        for other, t in tables.items()
        if other != alias and any(len({ids[other] for ids, _ in joined}) > 1 for joined in repeated)
    ]
    return Total(
        label=f"{func}({argument})",
        table=tables[alias].name,
        multiplied_by=multiplied_by,
        repeated_rows=len(repeated),
        reported=add_up(func, [values[position] for _, _, values in rows]),
        deduplicated=add_up(func, [joined[0][1] for joined in copies.values()]),
        groups=[
            (
                key,
                add_up(func, [value for _, value in pairs]),
                add_up(func, list(dict(pairs).values())),  # one value per row id
            )
            for key, pairs in groups.items()
        ]
        if grouped
        else [],
    )
