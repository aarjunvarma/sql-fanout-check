"""Streamlit demo: the total SQL returns beside the total with each row once."""

from contextlib import closing

import streamlit as st

from fanout_check import check
from fanout_check.cli import show
from fanout_check.sample import EXAMPLES, FIXES, SHOP, sample_db

MAX_APP_ROWS = 10_000


def run_query(sql):
    """Check the query, and only if that works, run it. Returns (totals, result)."""
    with closing(sample_db()) as database:  # new every time, so visitors share nothing
        totals = check(sql, database, max_rows=MAX_APP_ROWS)
        cursor = database.execute(sql)
        names = [column[0] for column in cursor.description]
        # Two columns may share a name (o.id, s.id); number them so both are shown.
        names = [n if names.count(n) == 1 else f"{n} ({i + 1})" for i, n in enumerate(names)]
        rows = cursor.fetchmany(100)
    return totals, [dict(zip(names, map(show, row), strict=True)) for row in rows]


st.title("Is your SQL total double-counted?")
st.write(
    "A join can copy a row, and SUM then adds it twice with no error. This app "
    "measures the rows of a small sample shop. Pick an example or edit the query."
)

example = st.selectbox("Example", list(EXAMPLES))
sql = st.text_area("One SELECT query", EXAMPLES[example], height=160, max_chars=2000, key=example)

try:
    totals, result = run_query(sql)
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

if example in FIXES:
    st.subheader("Wrong beside fixed")
    st.write("The example, and the same question asked with one row per order first.")
    versions = [("Double-counted", EXAMPLES[example]), ("Fixed", FIXES[example])]
    for column, (title, query) in zip(st.columns(2), versions, strict=True):
        checked, answer = run_query(query)
        with column:
            st.write(f"**{title}**")
            st.code(query, language="sql", wrap_lines=True)
            st.dataframe(answer, hide_index=True)
            if any(total.inflated for total in checked):
                st.write(":red[A row is counted more than once.]")
            else:
                st.write(":green[Every row is counted once.]")

with st.expander("Sample tables"):
    with closing(sample_db()) as database:
        for name in ("orders", "shipments", "payments"):
            cursor = database.execute(f"SELECT * FROM {name}")
            columns = [column[0] for column in cursor.description]
            st.write(f"**{name}**")
            st.dataframe([dict(zip(columns, row, strict=True)) for row in cursor], hide_index=True)
    st.code(SHOP.strip(), language="sql")
