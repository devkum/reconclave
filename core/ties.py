"""
core/ties.py: makes "keep one row per id" pick the same row every time. No AI here.

Removing repeats usually says: per review_id, keep the latest answer. If two rows have the same id AND the
same time, that rule doesn't say which one stays, and the database picks whichever it reads first. Two runs on
the same file then give slightly different numbers.

settle_ties() adds the table's other columns at the end of the sort. The rule Claude (or you) wrote still
decides; the extra columns only matter when it ends in a tie. Rows that tie on every column are identical, so it
doesn't matter which of those stays.

Analogy: sorting a sheet by date, then adding "then by" levels so rows with the same date always line up the same way.
"""

import sqlglot
from sqlglot import exp

INPUT = "{input}"
STAND_IN = "input_table_"   # {input} isn't valid SQL, so it gets a real name while the query is read
PICKS_BY_ORDER = (exp.RowNumber, exp.FirstValue, exp.LastValue, exp.First, exp.Last)


def _reads_input(select: exp.Select) -> str | None:
    """The name the select uses for {input}, or None if it reads from something else or groups the rows."""
    source = select.args.get("from_") or select.args.get("from")
    table = source.this if source else None
    if not isinstance(table, exp.Table) or table.name != STAND_IN or select.args.get("group"):
        return None
    return table.alias_or_name


def _add_columns(order: exp.Order | None, settled: list[exp.Expression], columns: list[str], prefix: str) -> exp.Order | None:
    """The sort with every column at the end that it doesn't use yet, or None if there is nothing to add."""
    plain = [*settled, *([o.this for o in order.expressions if isinstance(o, exp.Ordered)] if order else [])]
    used = {c.name.lower() for c in plain if isinstance(c, exp.Column)}
    left = [c for c in columns if c.lower() not in used]
    if not left:
        return None
    extra = [exp.Ordered(this=exp.column(c, table=prefix or None, quoted=True), nulls_first=False) for c in left]
    return exp.Order(expressions=[*(order.expressions if order else []), *extra])


def settle_ties(sql: str, columns: list[str]) -> str:
    """
    The same query, with ties settled. Unchanged (to the letter) when it picks no row by order, or when it is
    not a query this can read safely; the normal checks report what is wrong with those.
    """
    if INPUT not in sql:
        return sql
    try:
        tree = sqlglot.parse_one(sql.replace(INPUT, STAND_IN), read="duckdb")
    except sqlglot.errors.SqlglotError:
        return sql
    changed = False
    for select in tree.find_all(exp.Select):
        name = _reads_input(select)
        if name is None:
            continue
        prefix = name if select.args.get("joins") else ""
        for window in select.find_all(exp.Window):
            if window.find_ancestor(exp.Select) is not select or not isinstance(window.this, PICKS_BY_ORDER):
                continue
            order = _add_columns(window.args.get("order"), window.args.get("partition_by") or [], columns, prefix)
            if order:
                window.set("order", order)
                changed = True
        distinct = select.args.get("distinct")
        if distinct is not None and distinct.args.get("on") is not None:
            order = _add_columns(select.args.get("order"), [], columns, prefix)
            if order:
                select.set("order", order)
                changed = True
    return tree.sql(dialect="duckdb", pretty=True).replace(STAND_IN, INPUT) if changed else sql
