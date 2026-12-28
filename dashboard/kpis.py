"""
dashboard/kpis.py: the KPI row at the top of the dashboard and the report. No AI here.

A KPI card is one metric from the approved semantic layer: its value in the
latest complete month, the month before, and the % change. Analogy: the
"headline numbers" row at the top of a management pack.

The numbers come from the same compare_periods tool the agent uses, run through
run_tool(), so they are read-only, logged, and carry their SQL like any other
number in the app.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from core import database
from core.formatting import even_decimals, format_value
from core.naming import value_text, words
from schemas.context import DatasetContext
from tools.base import pct_change, resolve_table, table_date
from tools.registry import run_tool

MAX_CARDS = 4


@dataclass
class KPI:
    metric: str
    description: str
    unit: str
    period_a: str
    period_b: str
    value_a: float | None
    value_b: float | None
    pct_change: float | None
    sql: list[str] = field(default_factory=list)

    @property
    def texts(self) -> list[str]:
        """The value before and after as people read them, with the same number of decimals ('4.11', '3.90')."""
        values = [self.value_a, self.value_b]
        return even_decimals(values, [format_value(v, self.unit) for v in values])


def month_label(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def latest_complete_months(context: DatasetContext, db_path: Path | None = None) -> tuple[str, str] | None:
    """
    The last complete month in the data and the month before, e.g. ("2026-10", "2026-11").
    A month counts as complete if the data reaches its last day; otherwise the
    month before is used, so a half month is never compared with a full one.
    """
    tables = [t for t in context.tables if table_date(context, t.table)]
    metric_tables = {m.table for m in context.metrics}
    tables = [t for t in tables if t.table in metric_tables] or tables
    if not tables:
        return None
    t = tables[0]
    with database.get_reader(db_path) as con:
        where, column = table_date(context, t.table)
        last = con.execute(f'SELECT CAST(MAX("{column}") AS DATE) FROM {resolve_table(con, where)}').fetchone()[0]
    if last is None:
        return None
    if (last + timedelta(days=1)).month == last.month:   # the data stops before the month ends
        last = last.replace(day=1) - timedelta(days=1)
    previous = last.replace(day=1) - timedelta(days=1)
    return month_label(previous), month_label(last)


def part_cards(context, metric: str, only: dict, a: str, b: str, db_path, logger) -> list[KPI]:
    """Two cards for a part of a metric: how much it is, and what share of the whole."""
    result = run_tool("compare_periods", {"metric": metric, "period_a": a, "period_b": b, "filters": only}, context, db_path, logger)
    m, s = context.metric(metric), result.summary
    if result.error or m is None or s.get("share_of_all_a_pct") is None:
        return []
    part = ", ".join(value_text(v) for values in only.values() for v in (values if isinstance(values, list) else [values]))
    x, y = s["share_of_all_a_pct"], s["share_of_all_b_pct"]
    card = lambda name, unit, before, after, change: KPI(metric=name, description=m.description, unit=unit, period_a=a, period_b=b,
                                                         value_a=before, value_b=after, pct_change=change, sql=result.sql)
    return [card(f"{part}: {words(metric)}", m.unit, s["value_a"], s["value_b"], s["pct_change"]),
            card(f"{part}: share of {words(metric)}", "percent", x, y, pct_change(x, y))]


def kpi_cards(context: DatasetContext, db_path: Path | None = None, logger=None,
              periods: tuple[str, str] | None = None, first: str = "",
              only: dict | None = None) -> list[KPI]:
    """
    One KPI per metric (at most MAX_CARDS), for the latest complete month vs the one before. The metric the
    question is about comes first, then the additive totals. When the question is about a part of that metric
    (only = {"delivery_result": "Late"}), that part and its share of the whole lead.
    """
    periods = periods or latest_complete_months(context, db_path)
    if periods is None:
        return []
    a, b = periods
    metrics = sorted(context.metrics, key=lambda m: (m.name != first, not m.additive))[:MAX_CARDS]
    cards = part_cards(context, first, only, a, b, db_path, logger) if only else []
    for m in metrics[:MAX_CARDS - len(cards)]:
        result = run_tool("compare_periods", {"metric": m.name, "period_a": a, "period_b": b}, context, db_path, logger)
        if result.error:
            continue
        s = result.summary
        cards.append(KPI(metric=m.name, description=m.description, unit=m.unit, period_a=a, period_b=b,
                         value_a=s["value_a"], value_b=s["value_b"], pct_change=s["pct_change"], sql=result.sql))
    return cards
