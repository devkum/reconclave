"""
tools/base.py: shared plumbing for the analysis tools.

A "tool" is a Python function the AI is allowed to ask for:
"compare revenue between October and November", "break that change down by
city". The AI only picks the tool and its inputs; the tool writes the SQL
from the approved semantic layer, runs it on a read-only connection, and
returns real numbers. So the AI can never invent a figure or misdefine a metric.

This file holds the pieces every tool needs:
  ToolResult        the standard shape of every tool's answer
  parse_period      "2026-10" -> 1 Oct 2026 up to (not including) 1 Nov 2026
  metric_base_sql   the SQL that attaches a dimension (e.g. category) to a metric's table
  run_query         SQL guard + read-only execution + tidy rows
  Filter            'only Pune': the same tools on a slice of the data
  contribution_pts  a segment's change in percentage points of the starting total
"""

import math
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import duckdb
from pydantic import BaseModel

import config
from core import database, sql_guard
from core.query_checks import on_clean_tables
from schemas.context import ColumnInfo, DatasetContext, MetricDef


class ToolError(Exception):
    """A problem with the tool's inputs. The message tells the AI (or you) how to fix it."""


class HeaderError(ToolError):
    """Only the wording of a table is wrong, not the query: trying again doesn't use up a tool call."""


class QueryError(ToolError):
    """A custom query counts something more than once. Writing it properly doesn't use up a tool call either."""


class ToolResult(BaseModel):
    tool: str
    args: dict[str, Any]
    summary: dict[str, Any] = {}   # the headline numbers, e.g. value_a, value_b, change
    columns: list[str] = []
    rows: list[dict[str, Any]] = []
    row_count: int = 0             # rows the query returned (rows may be cut to TOOL_MAX_ROWS)
    sql: list[str] = []            # every query that produced these numbers
    tables_used: list[str] = []
    note: str = ""                 # warnings such as "no data for these filters"
    error: str = ""
    free_retry: bool = False       # the error was only about a table's headers, so it costs no tool call


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------

def parse_period(text: str) -> tuple[date, date, str]:
    """
    Turn a period into (start, end_exclusive, label).
      "2026-10"                   -> the whole of October 2026
      "2026-10-01..2026-10-15"    -> 1 to 15 October, both days included
    End is "exclusive" (the first day NOT included) so months of any length work the same way.
    """
    text = text.strip()
    try:
        if ".." in text:
            a, b = text.split("..")
            start, last = date.fromisoformat(a.strip()), date.fromisoformat(b.strip())
            if last < start:
                raise ToolError(f"Period '{text}' ends before it starts.")
            return start, last + timedelta(days=1), text
        year, month = (int(x) for x in text.split("-"))
        start = date(year, month, 1)
        end = date(year + month // 12, month % 12 + 1, 1)
        return start, end, text
    except (ValueError, TypeError):
        raise ToolError(f"Period '{text}' is not understood. Use 'YYYY-MM' or 'YYYY-MM-DD..YYYY-MM-DD'.")


# ---------------------------------------------------------------------------
# Looking things up in the semantic layer
# ---------------------------------------------------------------------------

def q(name: str) -> str:
    return f'"{name}"'


def resolve_table(con: duckdb.DuckDBPyConnection, table: str) -> str:
    """Use the cleaned table (clean_orders) when it exists, otherwise the raw one."""
    clean = f"{config.CLEAN_TABLE_PREFIX}{table}"
    return clean if clean in database.list_tables(con) else table


def get_metric(context: DatasetContext, name: str) -> MetricDef:
    metric = context.metric(name)
    if metric is None:
        known = ", ".join(m.name for m in context.metrics)
        raise ToolError(f"Unknown metric '{name}'. Available metrics: {known}.")
    return metric


def get_dimension(context: DatasetContext, name: str) -> ColumnInfo:
    """Find a dimension by 'column' or 'table.column'. Only dimension or status columns can be grouped by."""
    allowed = context.columns_with_role("dimension", "status")
    if "." in name:
        table, column = name.split(".", 1)
        found = [c for c in allowed if c.table == table and c.column == column]
    else:
        found = [c for c in allowed if c.column == name]
    if len(found) == 1:
        return found[0]
    options = ", ".join(f"{c.table}.{c.column}" for c in allowed)
    if len(found) > 1:
        raise ToolError(f"'{name}' is in several tables; write it as table.column. Options: {options}.")
    raise ToolError(f"Unknown dimension '{name}'. Dimensions you can group by: {options}.")


ROW_DATE = "row_date_"   # the name of a date brought in from another table


def join_path(context: DatasetContext, start: str, end: str) -> list[tuple[str, str, str]]:
    """
    How to get from one table to another over the approved relationships, as steps of
    (column in the table so far, next table, its key column):
      reviews -> customers = [(order_id, orders, order_id), (customer_id, customers, customer_id)]
    Each step looks up ONE row (many orders to one customer), so nothing is ever counted twice. The
    shortest way wins. Analogy: a VLOOKUP into a sheet that itself has a VLOOKUP into the next one.
    """
    paths, seen = [(start, [])], {start}
    while paths:
        here, path = paths.pop(0)
        if here == end:
            return path
        for r in context.relationships:
            if r.from_table == here and r.to_table not in seen:
                seen.add(r.to_table)
                paths.append((r.to_table, [*path, (r.from_column, r.to_table, r.to_column)]))
    for r in context.relationships:   # the other way round, one step only: any one matching row
        if r.from_table == end and r.to_table == start:
            return [(r.to_column, r.from_table, r.from_column)]
    if linked(context, start, end):
        raise ToolError(f"One row of '{start}' can match several rows of '{end}', so there is no single value to look up. "
                        "The join itself is fine and approved.")
    raise ToolError(f"The data has no link between '{start}' and '{end}', directly or through another table.")


def linked(context: DatasetContext, start: str, end: str) -> bool:
    """True if any chain of relationships connects two tables, whichever way each one points."""
    seen, todo = {start}, [start]
    while todo:
        here = todo.pop()
        for r in context.relationships:
            for a, b in ((r.from_table, r.to_table), (r.to_table, r.from_table)):
                if a == here and b not in seen:
                    seen.add(b)
                    todo.append(b)
    return end in seen


def level_names(path: list[tuple[str, str, str]]) -> tuple[str, str]:
    """
    The aliases of one level of a lookup: its table, and the level inside it. They contain the table's name, because
    a query can hold several lookups (a split and a filter) and the SQL guard knows each alias as one table.
    """
    return f"t{len(path)}_{re.sub(r'[^0-9a-zA-Z]', '_', path[0][1])}", f"n{len(path)}"


def lookup_sql(con, path: list[tuple[str, str, str]], column: str) -> tuple[str, list[str]]:
    """
    SQL for one row per key of the path's first table, with the wanted column from its last table, as
    (join_key, value), and the tables it reads. MIN keeps one row per key even if a key repeats, and always the same value.
    """
    _, table, key = path[0]
    source = resolve_table(con, table)
    if len(path) == 1:
        return f"SELECT {q(key)} AS join_key, MIN({q(column)}) AS value FROM {source} GROUP BY {q(key)}", [source]
    inner, tables = lookup_sql(con, path[1:], column)
    t, n = level_names(path)
    return (f"SELECT {t}.{q(key)} AS join_key, MIN({n}.value) AS value FROM {source} AS {t} "
            f"LEFT JOIN ({inner}) AS {n} ON {t}.{q(path[1][0])} = {n}.join_key GROUP BY {t}.{q(key)}"), [source, *tables]


SEVERAL = "(several)"   # the group for rows that match more than one value


def split_path(context: DatasetContext, start: str, end: str) -> tuple[list[tuple[str, str, str]], bool]:
    """
    (the steps from a table to a dimension's table, can one row match several rows on the way?). The first choice
    looks up one row at a time (join_path); otherwise the shortest way that may pass from one order to its
    many items.
    """
    both = [(r.from_table, r.from_column, r.to_table, r.to_column) for r in context.relationships]
    for edges, many in ((both, False), (both + [(t, tc, f, fc) for f, fc, t, tc in both], True)):
        paths, seen = [(start, [])], {start}
        while paths:
            here, path = paths.pop(0)
            if here == end:
                return path, many
            for a, a_col, b, b_col in edges:
                if a == here and b not in seen:
                    seen.add(b)
                    paths.append((b, [*path, (a_col, b, b_col)]))
    raise ToolError(f"The data has no link between '{start}' and '{end}', directly or through another table.")


def group_lookup_sql(con, path: list[tuple[str, str, str]], column: str) -> tuple[str, list[str]]:
    """
    Like lookup_sql, for a dimension on the many side: one row per key, with the value all its rows share, or
    "(several)" when they differ. An order with two items from one state belongs to that state; an order
    with items from two states goes in a group of its own. So every row is counted exactly once.
    """
    _, table, key = path[0]
    source = resolve_table(con, table)
    one = lambda v: f"CASE WHEN COUNT(DISTINCT {v}) > 1 THEN '{SEVERAL}' ELSE MIN({v}) END AS value"
    if len(path) == 1:
        return (f"SELECT {q(key)} AS join_key, {one(f'CAST({q(column)} AS VARCHAR)')} FROM {source} GROUP BY {q(key)}"), [source]
    inner, tables = group_lookup_sql(con, path[1:], column)
    t, n = level_names(path)
    return (f"SELECT {t}.{q(key)} AS join_key, {one(f'{n}.value')} FROM {source} AS {t} "
            f"LEFT JOIN ({inner}) AS {n} ON {t}.{q(path[1][0])} = {n}.join_key GROUP BY {t}.{q(key)}"), [source, *tables]


def reachable(context: DatasetContext, start: str, end: str) -> bool:
    try:
        return start == end or bool(join_path(context, start, end))
    except ToolError:
        return False


def table_date(context: DatasetContext, table: str) -> tuple[str, str] | None:
    """
    (table, column) of the date that puts this table's rows in months: the analysis's own date when the table can
    reach it ("by purchase date"), otherwise the table's time column. None if it has neither.
    """
    if context.analysis_date:
        where, column = context.analysis_date.split(".", 1)
        if reachable(context, table, where):
            return where, column
    info = context.table(table)
    if info is None or not info.time_column:
        return None
    if "." in info.time_column:
        where, column = info.time_column.split(".", 1)
        return where, column
    return table, info.time_column


def dated_source(con, context: DatasetContext, table: str) -> tuple[str, str, list[str]]:
    """
    (SQL to read a table from, the name of its date column, tables read). When the date lives in another
    table, the source is the table with that date looked up and added as one more column.
    """
    source, date_at = resolve_table(con, table), table_date(context, table)
    if date_at is None:
        raise ToolError(f"Table '{table}' has no time column.")
    where, column = date_at
    if where == table:
        return source, column, [source]
    path = join_path(context, table, where)
    lookup, tables = lookup_sql(con, path, column)
    return (f"(SELECT s.*, w.value AS {ROW_DATE} FROM {source} AS s LEFT JOIN ({lookup}) AS w "
            f"ON s.{q(path[0][0])} = w.join_key)"), ROW_DATE, [source, *tables]


def time_column(context: DatasetContext, metric: MetricDef) -> str:
    """The name of the date column in the metric's base table (metric_base_sql adds it when it lives elsewhere)."""
    date_at = table_date(context, metric.table)
    if date_at is None:
        raise ToolError(f"Metric '{metric.name}' is on table '{metric.table}', which has no time column.")
    return date_at[1] if date_at[0] == metric.table else ROW_DATE


def date_used(context: DatasetContext, metric_name: str) -> str:
    """'orders.order_purchase_timestamp': the date a metric's result was put in months by, to show beside it."""
    metric = context.metric(metric_name)
    date_at = table_date(context, metric.table) if metric else None
    return ".".join(date_at) if date_at else ""


def _attach(context: DatasetContext, con, metric: MetricDef, dim: ColumnInfo, alias: str, n: int) -> tuple[str, str, list[str]]:
    """(select expression, join SQL, extra tables) that adds one dimension to the metric's rows as `alias`."""
    if dim.table == metric.table:
        return f"m.{q(dim.column)} AS {alias}", "", []
    path, many = split_path(context, metric.table, dim.table)
    lookup, tables = (group_lookup_sql if many else lookup_sql)(con, path, dim.column)
    return f"d{n}.value AS {alias}", f" LEFT JOIN ({lookup}) AS d{n} ON m.{q(path[0][0])} = d{n}.join_key", tables


def metric_base_sql(con, context: DatasetContext, metric: MetricDef, dimension: ColumnInfo | None = None,
                    filters: list["Filter"] | None = None) -> tuple[str, list[str]]:
    """
    A WITH clause named "base": the metric's table, plus a column called
    "segment" holding the dimension when one is asked for, and columns f0, f1, ...
    holding each filter's dimension, so a tool can say "Pune only".

    If a dimension lives in another table (category is in products, revenue
    in orders), it is looked up through the approved relationships, through a middle
    table if need be (reviews -> orders -> customers). Every looked-up table is first
    reduced to one row per key, so a duplicate key there can never double count the
    metric. When one row can match several (an order with items from two sellers), it gets the value they
    share or the group "(several)". Analogy: a VLOOKUP that always returns exactly one match.
    """
    try:
        source, _, tables = dated_source(con, context, metric.table)
    except ToolError:   # no date at all: fine until a tool asks for a period
        source = resolve_table(con, metric.table)
        tables = [source]
    selects, joins = ["m.*"], ""
    wanted = ([("segment", dimension)] if dimension is not None else []) + \
             [(f"f{i}", f.dimension) for i, f in enumerate(filters or [])]
    for n, (alias, dim) in enumerate(wanted):
        select, join, extra = _attach(context, con, metric, dim, alias, n)
        selects.append(select)
        joins += join
        tables = [*tables, *(t for t in extra if t not in tables)]
    return f"WITH base AS (SELECT {', '.join(selects)} FROM {source} AS m{joins})", tables


# ---------------------------------------------------------------------------
# Filters: "only Pune", "only delivery partner DP03"
#
# An analyst never stops at "Pune fell". The next question is always "within
# Pune, what fell?", which needs the same tools on a slice of the data. A filter
# is {dimension: value} or {dimension: [values]}, e.g. {"city": "Pune"}.
# ---------------------------------------------------------------------------

class Filter(BaseModel):
    dimension: ColumnInfo
    values: list[str]

    @property
    def label(self) -> str:
        return f"{self.dimension.column} = {' or '.join(self.values)}"


def parse_filters(context: DatasetContext, filters: dict | None) -> list[Filter]:
    """{"city": "Pune"} -> [Filter(city, ["Pune"])], checking every dimension name."""
    out = []
    for name, values in (filters or {}).items():
        values = values if isinstance(values, list) else [values]
        if not values:
            raise ToolError(f"Filter '{name}' has no values.")
        out.append(Filter(dimension=get_dimension(context, name), values=[str(v) for v in values]))
    return out


def filters_where(filters: list[Filter]) -> str:
    """' AND CAST(f0 AS VARCHAR) IN ('Pune')' for each filter (text compare, so numbers and dates work too)."""
    sql = ""
    for i, f in enumerate(filters):
        listed = ", ".join("'" + v.replace("'", "''") + "'" for v in f.values)
        sql += f" AND CAST(f{i} AS VARCHAR) IN ({listed})"
    return sql


def filters_label(filters: list[Filter]) -> str:
    """'city = Pune; partner = DP03', or '' for no filters."""
    return "; ".join(f.label for f in filters)


def period_filter(metric: MetricDef, time_col: str, start: date, end: date, filters: list[Filter] | None = None) -> str:
    """WHERE conditions for one period plus the metric's own business filter (and any segment filters)."""
    where = f"{q(time_col)} >= DATE '{start}' AND {q(time_col)} < DATE '{end}'"
    if metric.filter:
        where += f" AND ({metric.filter})"
    return where + filters_where(filters or [])


# ---------------------------------------------------------------------------
# Running SQL safely and tidying the result
# ---------------------------------------------------------------------------

def clean_value(v: Any) -> Any:
    """Make a value safe to store as JSON: dates as text, Decimals as floats, NaN as None, 4 decimals max."""
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        v = float(v)
    if isinstance(v, float):
        return None if math.isnan(v) else round(v, 4)
    return v


def run_query(con: duckdb.DuckDBPyConnection, sql: str) -> tuple[list[str], list[dict[str, Any]], str]:
    """
    Check SQL with the guard, run it, and return (columns, rows, sql_that_ran).
    Even our own template SQL goes through the guard: the metric expressions
    and filters inside it were written by the AI, so they get checked too.
    A query on "orders" reads the cleaned orders once they exist, like every other tool.
    """
    check = sql_guard.validate_sql(on_clean_tables(sql, database.list_tables(con)), database.get_catalog(con))
    if not check.ok:
        raise ToolError(f"Query rejected by the SQL guard: {check.error}")
    try:
        cursor = con.execute(check.sql)
    except duckdb.Error as e:
        raise ToolError(f"Query failed: {str(e).splitlines()[0]}")
    columns = [d[0] for d in cursor.description]
    rows = [{c: clean_value(v) for c, v in zip(columns, row)} for row in cursor.fetchall()]
    return columns, rows, check.sql


def pct_change(a: float | None, b: float | None) -> float | None:
    """% change from a to b, or None when a is zero or missing (a % of nothing is meaningless)."""
    if a in (None, 0) or b is None:
        return None
    return round(100 * (b - a) / abs(a), 2)


def contribution_pts(change: float | None, total_a: float | None) -> float | None:
    """
    A part's change as percentage points of the STARTING total.

        Pune changed by -8.77M; total revenue in October was 87.7M
        -> Pune contributed -8.77 / 87.7 = -10.0 points to revenue growth.

    Unlike "share of the change", these always add up to the total % change
    (-6.7% = -10.0 points from Pune + 3.3 points from everyone else), never go
    above 100% when parts move in opposite directions, and read the way a
    finance team talks: "Pune took 10 points off growth".
    """
    if change is None or not total_a:
        return None
    return round(100 * change / abs(total_a), 2)
