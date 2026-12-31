"""Find SUM, COUNT and AVG totals that a join inflates, by measuring the rows."""

import math
from collections import defaultdict
from dataclasses import dataclass, replace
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
    """One thing in FROM or JOIN: a real table, or a subquery."""

    name: str  # real table name, or the name given to the subquery
    ref: str  # how the query refers to it (alias or name)
    columns: set  # lower-case column names
    row_id: list  # columns that identify one row: rowid, ctid, or a subquery's keys
    totals: set | None = None  # subquery only: its SUM and COUNT columns
    tainted: bool = False  # subquery only: it double-counts, so its numbers are wrong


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
    """Return one Total per SUM, COUNT or AVG in the query and in its subqueries.

    `connection` is a sqlite3 or psycopg 3 connection and `dialect` says which.
    Raises Unsupported, or a database or parser error, if it cannot check.
    """
    found = []  # every Total, subqueries first
    ctes = {}  # WITH name -> Table
    definitions = []  # "name AS (...)", needed to run anything that reads a WITH name

    def run(statement, params=None):
        if dialect == "postgres":
            # prepare=True makes the server refuse two statements in one string.
            return connection.execute(statement, params, prepare=True).fetchall()
        return connection.execute(statement, params or ()).fetchall()

    def scan(query, text, inside, bodies):
        """Check one SELECT, after the subqueries it reads. Returns its tables."""
        select_items, from_where, group_items = cut(text, dialect)
        if len(select_items) != len(query.selects):
            raise Unsupported("could not split the SELECT list")

        def inline(node, name, ref):
            return subquery(node, take(bodies, node, dialect), name, ref)

        tables = read_tables(query, run, dialect, ctes, inline)
        if bodies:
            raise Unsupported("could not separate the subqueries")
        check_filter_names(query, tables)
        wanted = find_totals(query, tables, dialect)
        if wanted:
            groups = group_columns(query, tables, select_items, group_items)
            values = [argument for _, _, argument in wanted]
            prefix = f"WITH {', '.join(definitions)} " if definitions else ""
            rows = read_rows(run, prefix, from_where, groups, tables, values, max_rows)
            for position, (func, alias, argument) in enumerate(wanted):
                total = measure(func, argument, alias, position, rows, tables, bool(groups))
                total.label += f" in {inside}" if inside else ""
                found.append(total)
        return tables

    def subquery(query, text, name, ref):
        """Check a subquery, then describe what it hands to the query around it."""
        before = len(found)
        tables = scan(query, text, name, inner_queries(text, dialect))
        table = output_of(query, tables, name, ref, dialect)
        inflated_here = any(total.inflated for total in found[before:])
        table.tainted = inflated_here or any(t.tainted for t in tables.values())
        return table

    query = parse(sql, dialect)
    run("EXPLAIN " + sql)  # the database rejects invalid SQL without running it
    bodies = inner_queries(sql, dialect)  # WITH queries come first in the text
    with_ = query.args.get("with_")
    for cte in with_.expressions if with_ else []:
        name = cte.args["alias"].this
        body = take(bodies, cte.this, dialect)
        ctes[fold(name, dialect)] = subquery(cte.this, body, name.name, name.sql(dialect))
        definitions.append(f"{name.sql(dialect)} AS ({body})")
    scan(query, sql, "", bodies)
    return found


def read_rows(run, prefix, from_where, groups, tables, values, max_rows):
    """One (group key, {alias: row identity}, values to add) per joined row."""
    row_ids = [f"{t.ref}.{column}" for t in tables.values() for column in t.row_id]
    count = run(f"{prefix}SELECT COUNT(*) {from_where}")[0][0]
    if count > max_rows:
        raise Unsupported(f"the join returns more than {max_rows:,} rows")
    records = run(f"{prefix}SELECT {', '.join(groups + row_ids + values)} {from_where}")
    if len(records) != count:  # for example, an aggregate slipped into the measurement
        raise Unsupported("could not read one line per joined row")
    rows = []
    for record in records:
        record = list(record)
        key = tuple(record[: len(groups)])
        position = len(groups)
        ids = {}
        for alias, table in tables.items():
            ids[alias] = tuple(map(repr, record[position : position + len(table.row_id)]))
            position += len(table.row_id)
        rows.append((key, ids, record[position:]))
    return rows


def fold(identifier, dialect):
    """A name the way the database compares it."""
    if dialect == "postgres" and identifier.quoted:
        return identifier.name
    return identifier.name.lower()


def parse(sql, dialect):
    """Parse the SQL and refuse shapes that cannot be checked."""
    statements = [
        s for s in sqlglot.parse(sql, read=dialect) if s and not isinstance(s, exp.Semicolon)
    ]
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise Unsupported("only a single SELECT statement can be checked")
    query = statements[0]

    for node, name in [
        (exp.Window, "window functions (OVER)"),
        (exp.Filter, "FILTER"),
        (exp.Lateral, "LATERAL"),
        (exp.TableSample, "TABLESAMPLE"),
        (exp.Pivot, "PIVOT"),
    ]:
        if query.find(node):
            raise Unsupported(f"{name} is not supported")

    with_ = query.args.get("with_")
    if with_ and with_.args.get("recursive"):
        raise Unsupported("WITH RECURSIVE is not supported")
    ctes = with_.expressions if with_ else []
    names = [fold(cte.args["alias"].this, dialect) for cte in ctes]
    for position, cte in enumerate(ctes):
        if not isinstance(cte.this, exp.Select) or cte.args["alias"].args.get("columns"):
            raise Unsupported("WITH must be name AS (SELECT ...), without a column list")
        # Databases disagree on what such a name means inside the WITH query.
        for table in cte.this.find_all(exp.Table):
            later = names[position:]
            named = isinstance(table.this, exp.Identifier) and not table.db
            if named and fold(table.this, dialect) in later:
                raise Unsupported(f"WITH: {table.name} is this query's own or a later name")

    for select in query.find_all(exp.Select):
        parent = select.parent
        inline = isinstance(parent, exp.Subquery) and isinstance(parent.parent, exp.From | exp.Join)
        named = isinstance(parent, exp.CTE) and parent.parent.parent is query
        if select is not query and not inline and not named:
            raise Unsupported("subqueries are only supported in FROM, JOIN and WITH")
        check_clauses(select)
    return query


def check_clauses(select):
    """Rules that apply to the main query and to every subquery."""
    if select.args.get("into") or select.args.get("locks"):
        raise Unsupported("SELECT INTO and FOR UPDATE are not supported")
    if select.args.get("distinct") and select.args["distinct"].args.get("on"):
        raise Unsupported("DISTINCT ON is not supported")
    group = select.args.get("group")
    if group and any(value for key, value in group.args.items() if key != "expressions"):
        raise Unsupported("ROLLUP, CUBE and GROUPING SETS are not supported")
    if not select.args.get("from_"):
        raise Unsupported("a SELECT without a FROM clause is not supported")

    # A function sqlglot does not know could be an aggregate we cannot check.
    for part in [*select.selects, select.args.get("having"), select.args.get("order")]:
        unknown = part and part.find(exp.Anonymous)
        if unknown:
            raise Unsupported(f"unknown function {unknown.name}() might be an aggregate")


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


def inner_queries(sql, dialect):
    """The original text of each outermost (SELECT ...) in the SQL, in order."""
    found, depth, opened, previous = [], 0, None, None
    for token in sqlglot.tokenize(sql, read=dialect):
        kind = token.token_type
        if kind == T.L_PAREN:
            depth += 1
        elif kind == T.SELECT and opened is None and previous and previous.token_type == T.L_PAREN:
            opened = (depth, token.start)
        elif kind == T.R_PAREN:
            if opened and depth == opened[0]:
                found.append(sql[opened[1] : previous.end + 1])
                opened = None
            depth -= 1
        previous = token
    return found


def take(bodies, query, dialect):
    """The next subquery's text, confirmed to be the one in the parse tree."""
    if not bodies or sqlglot.parse_one(bodies[0], read=dialect) != query:
        raise Unsupported("could not separate the subqueries")
    return bodies.pop(0)


def read_tables(query, run, dialect, ctes, inline):
    """Describe everything in FROM and JOIN. Returns {lower-case alias: Table}."""
    sources = [query.args["from_"].this] + [j.this for j in query.args.get("joins") or []]
    tables = {}
    for source in sources:
        alias = source.args.get("alias")
        if alias and alias.args.get("columns"):
            raise Unsupported("renaming columns in a table alias is not supported")
        if isinstance(source, exp.Subquery):
            extra = any(v for key, v in source.args.items() if key not in ("this", "alias"))
            if extra or not alias or not isinstance(source.this, exp.Select):
                raise Unsupported("a subquery must look like (SELECT ...) AS name")
            identifier = alias.this
        elif isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
            identifier = alias.this if alias else source.this
        else:
            raise Unsupported("FROM and JOIN must name a table or a subquery")
        if identifier.name.lower() in tables:
            raise Unsupported(f"two tables are both called {identifier.name}")

        ref = identifier.sql(dialect)
        if isinstance(source, exp.Subquery):
            table = inline(source.this, identifier.name, ref)
        elif not source.db and fold(source.this, dialect) in ctes:
            table = replace(ctes[fold(source.this, dialect)], ref=ref)
        else:
            table = look_up(source, ref, run, dialect)
        tables[identifier.name.lower()] = table
    return tables


def look_up(source, ref, run, dialect):
    """Ask the database about a real table: its columns and how to identify a row."""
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
    return Table(source.name, ref, columns, row_id)


def output_of(query, tables, name, ref, dialect):
    """What a subquery hands to the query around it.

    Its rows must be different from each other by construction, so that seeing
    one twice after a join can only mean the join copied it.
    """
    names, values = [], []
    for item in query.selects:
        identifier = item.args.get("alias") if isinstance(item, exp.Alias) else item.this
        named = isinstance(item, exp.Alias | exp.Column) and isinstance(identifier, exp.Identifier)
        if not named:
            raise Unsupported(f"give {item.sql(dialect)} in a subquery a name with AS")
        names.append(identifier)
        values.append(item.unalias())
    lower = [n.name.lower() for n in names]
    if len(set(lower)) < len(lower):
        raise Unsupported("two columns of a subquery have the same name")

    group = query.args.get("group")
    if group:
        keys = [group_key(node, query, values, tables) for node in group.expressions]
    elif any(value.find(exp.Sum, exp.Count, exp.Avg) for value in values):
        keys = []  # an aggregate without GROUP BY returns exactly one row
    elif query.args.get("distinct"):
        keys = range(len(values))
    else:
        raise Unsupported("a subquery must use GROUP BY, an aggregate or SELECT DISTINCT")

    totals = {
        column
        for column, value in zip(lower, values, strict=True)
        if isinstance(value, exp.Sum | exp.Count) and not isinstance(value.this, exp.Distinct)
    }
    return Table(name, ref, set(lower), [names[k].sql(dialect) for k in keys], totals)


def group_key(node, query, values, tables):
    """Which output column holds this GROUP BY expression? One of them must."""
    position = selected_item(node, query, tables)
    if position is not None:
        return position
    for position, value in enumerate(values):
        if isinstance(node, exp.Column) and isinstance(value, exp.Column):
            same_name = node.name.lower() == value.name.lower()
            if same_name and owner(node, tables) == owner(value, tables):
                return position
        elif node == value:
            return position
    raise Unsupported("a subquery must SELECT every column it groups by")


def selected_item(node, query, tables):
    """GROUP BY 1 and GROUP BY an_alias point at a SELECT item. Which one, if any?"""
    if isinstance(node, exp.Literal) and node.is_int:
        for item in query.selects:
            if isinstance(item, exp.Star) or (
                isinstance(item, exp.Column) and isinstance(item.this, exp.Star)
            ):
                raise Unsupported("GROUP BY a number after * is not supported")
        position = int(node.this) - 1
        if not 0 <= position < len(query.selects):
            raise Unsupported(f"GROUP BY {node.this} is out of range")
        return position
    if isinstance(node, exp.Column) and not node.table:
        name = node.name.lower()
        if not any(name in t.columns for t in tables.values()):
            for position, item in enumerate(query.selects):
                if item.alias.lower() == name:
                    return position
    return None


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
        if node.find_ancestor(exp.Select) is not query:
            continue  # belongs to a subquery, which is checked on its own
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

        alias = aliases.pop()
        table = tables[alias]
        if table.totals is not None and any(c.name.lower() not in table.totals for c in columns):
            raise Unsupported(
                f"{node.sql(dialect)}: only the SUM and COUNT columns of a subquery can be "
                "added up, because other columns may repeat"
            )
        if table.tainted:
            continue  # the right figure is unknown until the subquery is fixed
        total = (node.sql_name(), alias, argument.sql(dialect))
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
        position = selected_item(node, query, tables)
        columns.append(text if position is None else select_items[position])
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
