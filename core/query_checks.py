"""
core/query_checks.py: two things about a query someone else wrote (Claude's run_sql). No AI here.

  on_clean_tables()   reads the cleaned data. Claude writes FROM orders; the approved cleaning lives in
                      clean_orders, and so do the helper columns. The built-in tools already read those, so a
                      query that didn't would count other rows than the rest of the analysis.
  repeat_problem()    an order with three items appears three times once items are joined to it. Counting
                      those rows as orders, or averaging the order's score over them, counts it three times.

Analogy for the second: a guest list joined to the dishes each guest ordered. The number of lines is the number
of dishes, not the number of guests.
"""

import re

import duckdb
import sqlglot
from sqlglot import exp

import config
from core import database

SUMMING = (exp.Sum, exp.Avg, exp.Median)


# ---------------------------------------------------------------------------
# The cleaned tables
# ---------------------------------------------------------------------------

def on_clean_tables(sql: str, tables: list[str]) -> str:
    """The same query on the cleaned version of each table that has one. SQL that can't be read stays as it is."""
    clean = {t[len(config.CLEAN_TABLE_PREFIX):].lower(): t for t in tables if t.startswith(config.CLEAN_TABLE_PREFIX)}
    if not clean:
        return sql
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return sql
    named = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    changed = False
    for table in list(tree.find_all(exp.Table)):
        name = table.name.lower()
        if name not in clean or not isinstance(table.this, exp.Identifier):
            continue
        if name in named:   # WITH orders AS (SELECT ... FROM orders): only the one inside is the real table
            own = table.find_ancestor(exp.CTE)
            if own is None or own.alias_or_name.lower() != name:
                continue
        if not table.alias:
            table.set("alias", exp.TableAlias(this=exp.to_identifier(table.name)))   # orders.city keeps working
        table.set("this", exp.to_identifier(clean[name]))
        changed = True
    return tree.sql(dialect="duckdb") if changed else sql


# ---------------------------------------------------------------------------
# Rows counted more than once
# ---------------------------------------------------------------------------

def _entity(name: str) -> str:
    """What one row of a table is: 'clean_order_reviews' -> 'review', 'orders' -> 'order', 'categories' -> 'category'."""
    word = name.lower().removeprefix(config.CLEAN_TABLE_PREFIX).split("_")[-1]
    return re.sub(r"ies$", "y", word) if word.endswith("ies") else word.removesuffix("s")


def _sources(select: exp.Select) -> dict[str, str]:
    """{alias: table} for the plain tables a select reads side by side."""
    start = select.args.get("from_") or select.args.get("from")
    parts = [start.this if start else None, *(j.this for j in select.args.get("joins") or [])]
    return {p.alias_or_name: p.name for p in parts if isinstance(p, exp.Table)}


def _repeated(con, tree: exp.Expression, select: exp.Select, sources: dict[str, str], real: set[str]) -> set[str]:
    """The aliases whose rows appear more than once in the joined rows, found by counting them."""
    probe = exp.Select()
    for key in ("from_", "from", "joins", "where"):
        if select.args.get(key):
            value = select.args[key]
            probe.set(key, [v.copy() for v in value] if isinstance(value, list) else value.copy())
    looked = [a for a, t in sources.items() if t.lower() in real]
    if not looked:
        return set()
    probe = probe.select("COUNT(*)", *(f'COUNT("{a}")' for a in looked), *(f'COUNT(DISTINCT "{a}")' for a in looked),
                         dialect="duckdb")
    ctes = [c.copy() for c in tree.find_all(exp.CTE) if c is not select.find_ancestor(exp.CTE)]
    if ctes:
        probe.set("with_" if "with_" in exp.Select.arg_types else "with", exp.With(expressions=ctes))
    row = con.execute(probe.sql(dialect="duckdb")).fetchone()
    filled, distinct = row[1:1 + len(looked)], row[1 + len(looked):]
    out = set()
    for alias, n, d in zip(looked, filled, distinct):
        if n > d:   # unless the table simply holds identical rows of its own
            table = exp.to_identifier(sources[alias], quoted=True).sql(dialect="duckdb")
            total, unique = con.execute(f"SELECT COUNT(*), COUNT(DISTINCT t) FROM {table} AS t").fetchone()
            if total == unique:
                out.add(alias)
    return out


def _is_row_count(node: exp.Expression) -> bool:
    """COUNT(*), COUNT(x), COUNT_IF(...) or SUM(CASE WHEN ... THEN 1 ...): one per joined row."""
    if isinstance(node, exp.Count):
        return not isinstance(node.this, exp.Distinct)
    if isinstance(node, exp.CountIf):
        return True
    if isinstance(node, exp.Sum) and isinstance(node.this, exp.Case):
        given = [i.args.get("true") for i in node.this.args.get("ifs") or []]
        return bool(given) and all(isinstance(g, exp.Literal) for g in given)
    return False


def _values_from(node: exp.Expression) -> set[str]:
    """The tables whose own numbers are added up or averaged. A column that is only a condition is not a number."""
    inner = node.this
    if isinstance(inner, exp.Distinct):
        return set()
    if isinstance(inner, exp.Case):
        given = [i.args.get("true") for i in inner.args.get("ifs") or []] + [inner.args.get("default")]
        columns = [c for g in given if g is not None for c in g.find_all(exp.Column)]
    elif isinstance(inner, (exp.Predicate, exp.Cast)) and inner.find(exp.Predicate):
        return set()
    else:
        columns = [c for c in inner.find_all(exp.Column) if c.find_ancestor(exp.Case, exp.Window) is None]
    return {c.table for c in columns}


def repeat_problem(con: duckdb.DuckDBPyConnection, sql: str) -> str:
    """
    One sentence if the query counts, adds up or averages the same row more than once because of a join, or ''.
    A query this can't take apart gets no verdict: core/unique_counts.py still checks the counts a finding uses.
    """
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.SqlglotError:
        return ""
    real = {t.lower() for t in database.list_tables(con)} - {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    for select in tree.find_all(exp.Select):
        sources = _sources(select)
        if not select.args.get("joins") or len(sources) < 2:
            continue
        own = [n for e in select.expressions for n in e.find_all(exp.AggFunc)
               if n.find_ancestor(exp.Select) is select and n.find_ancestor(exp.Window) is None]
        if not own:
            continue
        try:
            twice = _repeated(con, tree, select, sources, real)
        except (duckdb.Error, sqlglot.errors.SqlglotError):
            continue
        if not twice:
            continue
        once = {_entity(t) for a, t in sources.items() if a not in twice}
        for node in own:
            inside = node.find_ancestor(exp.Alias)
            name = inside.alias if inside else ""
            if isinstance(node, SUMMING) and not _is_row_count(node):
                bad = _values_from(node) & twice
            elif _is_row_count(node):
                said = {w.removesuffix("s") if not w.endswith("ies") else w[:-3] + "y" for w in name.lower().split("_")}
                bad = {a for a in twice if _entity(sources[a]) in said} if not said & once else set()
            else:
                bad = set()
            if bad:
                one = _entity(sources[sorted(bad)[0]])
                others = sorted(once) or sorted({_entity(t) for a, t in sources.items() if a not in bad})
                return (f"This join repeats {one} rows: one {one} can match several "
                        f"{' or '.join(others)} rows, so '{name or node.sql()}' counts the same {one} more than "
                        f"once. Count each one once with COUNT(DISTINCT its id), or first reduce the other table to one row "
                        f"per {one} in a WITH step, then join. For a split by a group in another table, breakdown_by does "
                        "this for you.")
    return ""
