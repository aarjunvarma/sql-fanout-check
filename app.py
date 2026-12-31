"""Streamlit demo: the total SQL returns beside the total with each row once."""

from contextlib import closing

import streamlit as st

from fanout_check import check
from fanout_check.cli import show
from fanout_check.sample import SHOP, sample_db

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
MAX_APP_ROWS = 10_000

st.title("Is your SQL total double-counted?")
st.write(
    "A join can copy a row, and SUM then adds it twice with no error. This app "
    "measures the rows of a small sample shop. Pick an example or edit the query."
)

example = st.selectbox("Example", list(EXAMPLES))
sql = st.text_area("One SELECT query", EXAMPLES[example], height=160, max_chars=2000, key=example)

try:
    with closing(sample_db()) as database:  # new every run, so visitors share nothing
        totals = check(sql, database, max_rows=MAX_APP_ROWS)
        cursor = database.execute(sql)
        names = [column[0] for column in cursor.description]
        # Two columns may share a name (o.id, s.id); number them so both are shown.
        names = [n if names.count(n) == 1 else f"{n} ({i + 1})" for i, n in enumerate(names)]
        result = [dict(zip(names, map(show, row), strict=True)) for row in cursor.fetchmany(100)]
except Exception as error:
    st.warning(f"Could not check this query, so it is not marked as safe. {error}")
else:
    st.subheader("What your query returns")
    st.dataframe(result, hide_index=True)

    if not totals:
        st.info("Nothing to check: no SUM, COUNT or AVG that a join could inflate.")
    for total in totals:
        st.subheader(total.label)
        left, right = st.columns(2)
        left.metric("Reported (joined rows)", show(total.reported))
        right.metric("Each row counted once", show(total.deduplicated))
        if total.inflated:
            st.error(
                f"{total.repeated_rows} row(s) of {total.table} are counted more than "
                f"once. Multiplied by: {', '.join(total.multiplied_by)}."
            )
        else:
            st.success(f"Each row of {total.table} is counted once in this data.")
        if total.groups:
            st.dataframe(
                [
                    {
                        "group": ", ".join(map(show, key)),
                        "reported": show(reported),
                        "each row once": show(deduplicated),
                    }
                    for key, reported, deduplicated in total.groups
                ],
                hide_index=True,
            )

with st.expander("Sample tables"):
    with closing(sample_db()) as database:
        for name in ("orders", "shipments", "payments"):
            cursor = database.execute(f"SELECT * FROM {name}")
            columns = [column[0] for column in cursor.description]
            st.write(f"**{name}**")
            st.dataframe([dict(zip(columns, row, strict=True)) for row in cursor], hide_index=True)
    st.code(SHOP.strip(), language="sql")
