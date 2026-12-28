"""
tools/cause_tools.py: what could be behind a change? A search that doesn't need to know what to look for. No AI here.

A list of usual suspects always misses something, so find_causes looks at everything the approved
semantic layer offers:

  groups         every dimension that can be linked to the metric (city, plan, delivery result, ...).
                 For each group: what would the change have been WITHOUT it?
  unusual days   days with far more or fewer rows than the same weekday normally has (a sale, an
                 outage, a holiday), treated as one more group
  other metrics  how every other metric moved between the same periods, next to its usual move

The key number is explained_pct: how much of the change goes away when the group is left out.
If the score fell 0.21 and it would have fallen 0.03 without the late orders, late orders explain 86%.
A group that merely moved with everyone else explains 0, however big it is. Still, leaving out more than half
of a business changes any result, so groups are ranked by beyond_size_pct: what they explain minus their own
size. A tenth of the orders that explains most of a drop comes before a half that does. If the best group explains
little, the cause has not been found yet, and the result says so.

Two things it can't do: find a cause that isn't in the data, and prove that a group caused the change.
Explained parts of different groups overlap (late orders AND Rio), so they are never added up.

Analogy: a mechanic who can't see the fault disconnects one part at a time and listens for whether
the noise stops.
"""

from collections import defaultdict
from datetime import date, timedelta
from statistics import median

import duckdb

from schemas.context import ColumnInfo, DatasetContext, MetricDef
from tools.base import (
    SEVERAL, ToolError, ToolResult, filters_label, get_metric, linked, metric_base_sql, parse_filters, parse_period, 
    pct_change, period_filter, q, resolve_table, run_query, table_date, time_column,
)
from tools.generic import BLANK, NO_DATA, _metric_value, _segments, _with_filters, share_of_all, whole_metric

MAX_GROUPS = 200        # a dimension with more values than this is an id in disguise
MAX_SHARE = 0.80        # leaving out nearly everything says nothing about the group
MIN_SHARE = 0.005       # a handful of rows can't be told from noise
MAX_MIXED = 0.50        # a split where most rows match several values says little
PER_DIMENSION = 2       # groups tested exactly per dimension, and shown
SHOWN_GROUPS = 10
MAIN_CAUSE_PCT = 50     # below this, no single group explains most of the change
SPIKE_RATIO = 1.8       # a day needs at least this many times its usual volume (or as little as 1 / this)
RARE_BUT_MANY = 30      # rows on a day that count as plenty even when the usual level is close to zero
MIN_DAYS = 21           # daily volume is only judged when there are enough days with data
MIN_STRETCH = 3         # unusual days in a row before another date of the record is worth a mention
MAX_STRETCHES = 3
USUAL_MONTHS = 6        # months of history behind a metric's usual move


def adds_up(m: MetricDef) -> bool:
    """Totals and counts are compared by growth; averages and rates by their level."""
    return m.additive or m.expression.strip().upper().startswith("COUNT")


def explained(m: MetricDef, a: float, b: float, rest_a: float | None, rest_b: float | None) -> tuple[float, float] | None:
    """(the change without the group, % of the change that goes away without it), or None if it can't be worked out."""
    if None in (rest_a, rest_b) or (adds_up(m) and (not a or not rest_a)):
        return None
    full = 100 * (b - a) / a if adds_up(m) else b - a
    rest = 100 * (rest_b - rest_a) / rest_a if adds_up(m) else rest_b - rest_a
    if not full:
        return None
    return rest, max(0.0, min(100.0, 100 * (1 - rest / full)))


def scan_dimensions(context: DatasetContext, m: MetricDef) -> tuple[list[ColumnInfo], dict[str, str]]:
    """The dimensions worth trying, and those that can't split the metric's rows, each with the reason."""
    derived = {(d.table, d.name): d.expression for d in context.derived}
    use, unlinked = [], {}
    for c in context.columns_with_role("dimension", "status"):
        built_from = derived.get((c.table, c.column), "") if c.table == m.table else ""
        own = c.table == m.table and (c.column.lower() in m.expression.lower())
        if own or any(x.column in built_from and x.column in m.expression for x in context.columns if x.table == m.table):
            continue   # splitting a score by the score itself explains everything and nothing
        if linked(context, m.table, c.table):
            use.append(c)
        else:
            unlinked[f"{c.table}.{c.column}"] = f"no link between {m.table} and {c.table}"
    return use, unlinked


def _without(con, context, m, dim, segment, periods, filters) -> tuple[list[float | None], list[str]]:
    """The metric in each period with one group left out, computed exactly (works for ratios and distinct counts too)."""
    t = time_column(context, m)
    base, _ = metric_base_sql(con, context, m, dim, filters)
    keep = "segment IS NOT NULL" if segment == BLANK else "segment IS DISTINCT FROM '" + str(segment).replace("'", "''") + "'"
    values, ran = [], []
    for start, end, _ in periods:
        _, rows, sql = run_query(con, f"{base} SELECT {m.expression} AS value FROM base "
                                      f"WHERE {period_filter(m, t, start, end, filters)} AND {keep}")
        values.append(rows[0]["value"] if rows else None)
        ran.append(sql)
    return values, ran


def scan_groups(con, context, m, dim: ColumnInfo, period_a: str, period_b: str, a: float, b: float,
                filters) -> tuple[list[dict], list[str], str]:
    """The groups of one dimension that explain most of the change: (rows, sql, why it couldn't be scanned or '')."""
    segments, ran, _, _, _ = _segments(con, context, m, f"{dim.table}.{dim.column}", period_a, period_b, filters)
    if not 2 <= len(segments) <= MAX_GROUPS:
        return [], [], "" if len(segments) < 2 else "too many groups"
    na, nb = sum(s["rows_a"] or 0 for s in segments), sum(s["rows_b"] or 0 for s in segments)
    growth = b / a if a else 0
    mixed = next((s for s in segments if s["segment"] == SEVERAL), None)
    if mixed and nb and (mixed["rows_b"] or 0) > MAX_MIXED * nb:
        return [], [ran], f"most rows of {m.table} match several values"

    def rough(s) -> float:
        """How far the group pulled the total away from where it would have gone. Only used to pick candidates."""
        va, vb = s["value_a"] or 0, s["value_b"] or 0
        if adds_up(m):
            return abs(vb - va * growth)
        return abs((s["rows_b"] or 0) / nb * (vb - a) - (s["rows_a"] or 0) / na * (va - a)) if na and nb else 0

    shares = lambda s: ((s["rows_a"] or 0) / na, (s["rows_b"] or 0) / nb) if na and nb else (0, 0)
    fit = [s for s in segments if MIN_SHARE <= max(shares(s)) and max(shares(s)) <= MAX_SHARE]
    periods, rows, sql = [parse_period(period_a), parse_period(period_b)], [], [ran]
    for s in sorted(fit, key=rough, reverse=True)[:PER_DIMENSION]:
        (rest_a, rest_b), queries = _without(con, context, m, dim, s["segment"], periods, filters)
        found = explained(m, a, b, rest_a, rest_b)
        sql += queries
        if found:
            share_a, share_b = shares(s)
            size = 100 * max(share_a, share_b)
            if adds_up(m) and a > 0 and b > 0:   # for a total, a group's size is its part of the total
                size = 100 * max((s["value_a"] or 0) / a, (s["value_b"] or 0) / b)
            rows.append({"factor": dim.column, "group": str(s["segment"]), "share_a_pct": round(100 * share_a, 1),
                         "share_b_pct": round(100 * share_b, 1), "value_a": s["value_a"], "value_b": s["value_b"],
                         "change_without": round(found[0], 4), "explained_pct": round(found[1], 1),
                         "beyond_size_pct": round(max(0.0, found[1] - size), 1)})
    return rows, sql, ""


def daily_rows(con, context, m, start: date, end: date, filters) -> tuple[dict[date, int], str]:
    """How many of the metric's rows fall on each day."""
    t = time_column(context, m)
    base, _ = metric_base_sql(con, context, m, filters=filters)
    _, rows, ran = run_query(con, f"{base} SELECT CAST({q(t)} AS DATE) AS day, COUNT(*) AS n FROM base "
                                  f"WHERE {period_filter(m, t, start, end, filters)} GROUP BY 1 ORDER BY 1")
    return {date.fromisoformat(str(r["day"])[:10]): r["n"] for r in rows}, ran


def unusual_days(daily: dict[date, int]) -> list[dict]:
    """Days far above or below the same weekday's typical volume, the most extra (or missing) rows first. A judgement on volume only."""
    if len(daily) < MIN_DAYS:
        return []
    by_weekday = defaultdict(list)
    for day, n in daily.items():
        by_weekday[day.weekday()].append((day, n))
    found = []
    for day, n in daily.items():
        others = [x for d, x in by_weekday[day.weekday()] if d != day]   # not itself: a huge day would hide in its own average
        # Rare events (2 cancellations on a usual Saturday) are too few to judge, unless the day itself has plenty (393).
        if len(others) < 3 or (median(others) < 5 and n < RARE_BUT_MANY):
            continue
        typical = max(median(others), 1)
        spread = median([abs(x - typical) for x in others]) / 0.6745
        ratio = n / typical
        if (ratio >= SPIKE_RATIO or ratio <= 1 / SPIKE_RATIO) and abs(n - typical) >= 3.5 * spread:
            found.append({"day": day.isoformat(), "rows": n, "typical": round(typical, 1), "times_typical": round(ratio, 2)})
    return sorted(found, key=lambda r: abs(r["rows"] - r["typical"]), reverse=True)


def spike_group(con, context, m, days: list[dict], period_a, period_b, a, b, filters) -> tuple[dict | None, list[str]]:
    """What the change would have been without the unusual days, as one more row next to the groups."""
    t = time_column(context, m)
    base, _ = metric_base_sql(con, context, m, filters=filters)
    listed = ", ".join(f"DATE '{d['day']}'" for d in days)
    values, sql = {}, []
    for name, period in (("a", period_a), ("b", period_b)):
        start, end, _ = parse_period(period)
        _, rows, ran = run_query(con, (
            f"{base} SELECT CAST({q(t)} AS DATE) IN ({listed}) AS unusual, {m.expression} AS value, COUNT(*) AS n "
            f"FROM base WHERE {period_filter(m, t, start, end, filters)} GROUP BY 1"))
        sql.append(ran)
        values[name] = {r["unusual"]: r for r in rows}
    get = lambda p, u, k: (values[p].get(u) or {}).get(k)
    found = explained(m, a, b, get("a", False, "value"), get("b", False, "value"))
    if not found:
        return None, sql
    share = lambda p: round(100 * (get(p, True, "n") or 0) / max(1, (get(p, True, "n") or 0) + (get(p, False, "n") or 0)), 1)
    return {"factor": "unusual_days", "group": ", ".join(d["day"] for d in days), "share_a_pct": share("a"),
            "share_b_pct": share("b"), "value_a": get("a", True, "value"), "value_b": get("b", True, "value"),
            "change_without": round(found[0], 4), "explained_pct": round(found[1], 1),
            "beyond_size_pct": round(max(0.0, found[1] - max(share("a"), share("b"))), 1)}, sql


def other_dates(con, context, m, start: date, end: date) -> list[dict]:
    """
    Stretches of days with far more or fewer rows than usual on the OTHER dates of the same record: when orders were
    delivered, or were due, while the analysis counts them by purchase date. An event hits what is under way at that
    moment: a strike in late May delays orders placed in mid-May, and by purchase date nothing looks odd in late May.
    Looks one period further, because what was started in the last period ends after it.
    """
    used = table_date(context, m.table)
    # Never past the last new record: once nothing new comes in, every later date runs dry, and that is no event.
    _, rows, _ = run_query(con, f"SELECT CAST(MAX({q(used[1])}) AS DATE) AS day FROM {resolve_table(con, used[0])}")
    newest = date.fromisoformat(str(rows[0]["day"])[:10])
    last, found = min(end + (end - start) / 2, newest + timedelta(days=1)), []
    for c in context.columns_with_role("timestamp"):
        if c.table not in (used[0], m.table) or (c.table, c.column) == used:
            continue
        day = f"TRY_CAST({q(c.column)} AS DATE)"
        try:
            _, rows, _ = run_query(con, f"SELECT {day} AS day, COUNT(*) AS n FROM {resolve_table(con, c.table)} "
                                        f"WHERE {day} >= DATE '{start}' AND {day} < DATE '{last}' GROUP BY 1 ORDER BY 1")
        except (ToolError, duckdb.Error):
            continue   # this column doesn't hold dates after all
        daily = {date.fromisoformat(str(r["day"])[:10]): r["n"] for r in rows if r["day"]}
        if not daily:
            continue
        for n in range((max(daily) - min(daily)).days):   # a day on which nothing happened has no row at all
            daily.setdefault(min(daily) + timedelta(days=n), 0)
        for run in stretches(unusual_days(daily)):
            days = [run[0] + timedelta(days=n) for n in range((run[1] - run[0]).days + 1)]
            typical = sum(median([x for d, x in daily.items() if d.weekday() == day.weekday() and d != day]) for day in days)
            found.append({"date_column": f"{c.table}.{c.column}", "from": days[0].isoformat(), "to": days[-1].isoformat(),
                          "rows": sum(daily[d] for d in days), "typical": round(typical),
                          "rows_in_next_7_days": sum(daily.get(days[-1] + timedelta(days=n), 0) for n in range(1, 8))})
    return sorted(found, key=lambda r: abs(r["rows"] - r["typical"]), reverse=True)[:MAX_STRETCHES]


STAGES = ("Finished before", "Under way", "Started later")


def under_way(con, context, m, event: dict, period_a: str, period_b: str, a, b, filters) -> dict:
    """
    The fair test of an event: split each period's rows by where they stood when it began. Finished before it, under way
    at that moment, or started later. An event holds up what is under way, and what it holds up finishes late, often long
    after the period: a count of what finished during the event misses exactly those rows.

    The earlier period is cut at the same day, because whatever takes long always straddles a date; only a clear
    difference between the two says something. For a part of a count (late orders), each stage also gets its share of all
    rows (late orders among all orders on the way), and explained_pct says how much of the change comes from a higher
    share among what was under way.
    """
    where, column = event["date_column"].split(".", 1)
    if where != m.table or not adds_up(m) or table_date(context, m.table)[0] != m.table:
        return {}
    (start_a, end_a, _), (start_b, end_b, _) = parse_period(period_a), parse_period(period_b)
    began = date.fromisoformat(event["from"])
    if not start_b < began < end_b:
        return {}
    t = time_column(context, m)

    def by_stage(m, fs) -> list[dict]:
        base, _ = metric_base_sql(con, context, m, filters=fs)
        sides = []
        for start, end in ((start_a, end_a), (start_b, end_b)):
            cut = min(start + (began - start_b), end)
            _, rows, _ = run_query(con, (
                f"{base} SELECT CASE WHEN CAST({q(t)} AS DATE) >= DATE '{cut}' THEN '{STAGES[2]}' "
                f"WHEN TRY_CAST({q(column)} AS DATE) < DATE '{cut}' THEN '{STAGES[0]}' "
                f"WHEN TRY_CAST({q(column)} AS DATE) >= DATE '{cut}' THEN '{STAGES[1]}' END AS stage, {m.expression} AS value "
                f"FROM base WHERE {period_filter(m, t, start, end, fs)} GROUP BY 1"))
            sides.append({r["stage"]: r["value"] or 0 for r in rows})
        return sides

    part_a, part_b = by_stage(m, filters)
    stages = [{"stage": s, "value_a": part_a.get(s, 0), "value_b": part_b.get(s, 0)} for s in STAGES]
    out = {"cut_at": [min(start_a + (began - start_b), end_a).isoformat(), began.isoformat()], "stages": stages}
    if m.additive and (filters or m.name == context.question_metric):
        all_a, all_b = by_stage(whole_metric(context, m), [])
        share = lambda part, whole: round(100 * part / whole, 1) if whole else None
        for r in stages:
            r |= {"all_a": all_a.get(r["stage"], 0), "all_b": all_b.get(r["stage"], 0)}
            r |= {"share_a_pct": share(r["value_a"], r["all_a"]), "share_b_pct": share(r["value_b"], r["all_b"])}
        hit = stages[1]
        if hit["all_a"] and hit["all_b"] and b != a:
            extra = hit["value_b"] - hit["value_a"] / hit["all_a"] * hit["all_b"]
            out["explained_pct"] = round(max(0.0, min(100.0, 100 * extra / (b - a))), 1)
    return out


def stretches(days: list[dict]) -> list[tuple[date, date]]:
    """Unusual days close together and all on the same side (all quiet or all busy), as (first day, last day)."""
    out = []
    for d in sorted(days, key=lambda d: d["day"]):
        day, busy = date.fromisoformat(d["day"]), d["times_typical"] > 1
        if out and out[-1][2] == busy and (day - out[-1][1]).days <= 3:
            out[-1][1] = day
            out[-1][3] += 1
        else:
            out.append([day, day, busy, 1])
    return [(first, last) for first, last, _, n in out if n >= MIN_STRETCH]


def usual_move(con, context, m, period_a: str, filters) -> float | None:
    """The metric's typical month-to-month move in the months before, in %. None for other periods or a short history."""
    if len(period_a) != 7:
        return None
    first = date(int(period_a[:4]), int(period_a[5:]), 1)
    for _ in range(USUAL_MONTHS):
        first = (first - timedelta(days=1)).replace(day=1)
    _, last, _ = parse_period(period_a)
    t = time_column(context, m)
    base, _ = metric_base_sql(con, context, m, filters=filters)
    _, rows, _ = run_query(con, f"{base} SELECT CAST(DATE_TRUNC('month', {q(t)}) AS DATE) AS month, {m.expression} AS value "
                                f"FROM base WHERE {period_filter(m, t, first, last, filters)} GROUP BY 1 ORDER BY 1")
    values = [r["value"] for r in rows]
    moves = [abs(x) for x in (pct_change(x, y) for x, y in zip(values, values[1:]) if x is not None and y is not None)
             if x is not None]
    return round(median(moves), 1) if len(moves) >= 3 else None


def other_metrics(con, context, main: MetricDef, period_a: str, period_b: str, filters: dict | None) -> list[dict]:
    """How every other metric moved between the same periods, the most out of line first."""
    out = []
    for m in context.metrics:
        if m.name == main.name or table_date(context, m.table) is None:
            continue
        try:
            fs = parse_filters(context, filters)
            a, _, _, _, _ = _metric_value(con, context, m, period_a, fs)
            b, _, _, _, _ = _metric_value(con, context, m, period_b, fs)
            change = pct_change(a, b)
            if change is None:
                continue
            out.append({"metric": m.name, "value_a": a, "value_b": b, "pct_change": change,
                        "usual_move_pct": usual_move(con, context, m, period_a, fs)})
        except (ToolError, duckdb.Error):
            continue   # this metric can't be filtered or dated the same way: leave it out rather than guess
    return sorted(out, key=lambda r: abs(r["pct_change"]) / max(r["usual_move_pct"] or 5, 1), reverse=True)


def check_part(con, context, m, filters: dict | None, period_a: str, period_b: str) -> None:
    """Stop when no row of either period belongs to the part ('late' instead of 'Late'), and say which values exist."""
    for name, value in (filters or {}).items():
        segments, *_ = _segments(con, context, m, name, period_a, period_b)
        found = [str(s["segment"]) for s in segments]
        if value not in found:
            raise ToolError(f"No rows have {name} = '{value}'. Values in these periods: {', '.join(sorted(found)[:20]) or 'none'}.")


def change_facts(con, context: DatasetContext, metric: str, period_a: str, period_b: str, filters: dict | None = None) -> dict:
    """
    The plain facts about a change, for whoever is about to think of causes: its size next to the metric's usual
    move, unusual days, and what else moved. Not which groups explain it: a list written after seeing the answer
    only repeats the answer. With filters the change is that of one part ("late orders"); the rest still covers all rows,
    because that is the background the part is seen against.
    """
    m, fs = get_metric(context, metric), parse_filters(context, filters)
    check_part(con, context, m, filters, period_a, period_b)
    a, _, label_a, _, _ = _metric_value(con, context, m, period_a, fs)
    b, _, label_b, _, _ = _metric_value(con, context, m, period_b, fs)
    if a is None or b is None:
        raise ToolError(NO_DATA)
    spans = [parse_period(p)[:2] for p in (period_a, period_b)]
    daily, _ = daily_rows(con, context, m, min(s for s, _ in spans), max(e for _, e in spans), [])
    days = [d for d in unusual_days(daily) if any(s <= date.fromisoformat(d["day"]) < e for s, e in spans)][:3]
    return {"metric": metric, "table": m.table, "period_a": label_a, "period_b": label_b, "value_a": a, "value_b": b,
            "pct_change": pct_change(a, b), "usual_move_pct": usual_move(con, context, m, period_a, fs),
            **({"filter": filters_label(fs)} if fs else {}),
            **(share_of_all(con, context, m, period_a, period_b, a, b) if fs or metric == context.question_metric else {}),
            "unusual_days": days, "other_metrics": other_metrics(con, context, m, period_a, period_b, None),
            "other_dates": other_dates(con, context, m, min(s for s, _ in spans), max(e for _, e in spans))}


def find_causes(con: duckdb.DuckDBPyConnection, context: DatasetContext, metric: str, period_a: str, period_b: str,
                filters: dict | None = None) -> ToolResult:
    """Scan every group, unusual day and other metric for what could be behind a change. See the notes at the top."""
    m = get_metric(context, metric)
    fs = parse_filters(context, filters)
    a, rows_a, label_a, tables, s1 = _metric_value(con, context, m, period_a, fs)
    b, rows_b, label_b, _, s2 = _metric_value(con, context, m, period_b, fs)
    args = {"metric": metric, "period_a": period_a, "period_b": period_b, "filters": filters}
    if a is None or b is None:
        return ToolResult(tool="find_causes", args=args, note=NO_DATA, sql=[s1, s2])
    if a == b:
        raise ToolError(f"{metric} did not change between {period_a} and {period_b}, so there is nothing to explain.")

    dims, unlinked = scan_dimensions(context, m)
    already = {(f.dimension.table, f.dimension.column) for f in fs}
    rows, sql, scanned, best = [], [s1, s2], [], {}
    for dim in dims:
        if (dim.table, dim.column) in already:
            continue
        found, ran, why_not = scan_groups(con, context, m, dim, period_a, period_b, a, b, fs)
        rows, sql = rows + found, sql + ran
        if why_not:
            unlinked[f"{dim.table}.{dim.column}"] = why_not
            continue
        scanned.append(f"{dim.table}.{dim.column}")
        top = max(found, key=lambda x: (x["beyond_size_pct"], x["explained_pct"]), default=None)
        if top:
            best[dim.column] = {"group": top["group"], "explained_pct": top["explained_pct"],
                                "beyond_size_pct": top["beyond_size_pct"]}

    days = []
    for period in (period_a, period_b):
        start, end, _ = parse_period(period)
        days.append((start, end))
    daily, ran = daily_rows(con, context, m, min(s for s, _ in days), max(e for _, e in days), fs)
    sql.append(ran)
    spikes = [d for d in unusual_days(daily) if any(s <= date.fromisoformat(d["day"]) < e for s, e in days)][:3]
    if spikes:
        row, ran = spike_group(con, context, m, spikes, period_a, period_b, a, b, fs)
        rows, sql = rows + ([row] if row else []), sql + ran

    rows.sort(key=lambda r: (r["beyond_size_pct"], r["explained_pct"]), reverse=True)
    top = rows[0]["explained_pct"] if rows else 0.0
    summary = {"metric": metric, "period_a": label_a, "period_b": label_b, "value_a": a, "value_b": b,
               "change": round(b - a, 4), "pct_change": pct_change(a, b),
               "change_without_is": "% change" if adds_up(m) else "change in the metric's own unit",
               "top_explained_pct": top, "groupings_scanned": len(scanned), "best_group_per_split": best,
               "other_metrics": other_metrics(con, context, m, period_a, period_b, filters), "unusual_days": spikes}
    events = other_dates(con, context, m, min(s for s, _ in days), max(e for _, e in days))
    if events:
        for event in events:
            event.update(under_way(con, context, m, event, period_a, period_b, a, b, fs))
        summary["unusual_on_other_dates"] = events
    if adds_up(m) and (fs or metric == context.question_metric):
        summary.update(share_of_all(con, context, m, period_a, period_b, a, b))
    if unlinked:
        summary["not_scanned"] = unlinked
    _with_filters(args, summary, fs)
    verdict = (f"The strongest group explains {top:g}% of the change. " + (
        "Test whether it is the cause or only goes along with it." if top >= MAIN_CAUSE_PCT else
        "Most of the change is still unexplained: test other causes, or say in the answer that most of it is unexplained."))
    return ToolResult(
        tool="find_causes", args=args, summary=summary, columns=list(rows[0]) if rows else [], rows=rows[:SHOWN_GROUPS],
        row_count=min(len(rows), SHOWN_GROUPS), sql=sql, tables_used=tables,
        note=verdict + " Explained parts overlap, so never add them up. An unusual day is not a cause by itself."
             + (" unusual_on_other_dates shows when something else happened to these records: follow it up, it may be the cause. "
                "Its stages are the test of such an event: compare what was under way with the same cut a period earlier. No "
                "records are missing when rows_in_next_7_days is back to normal." if events else ""))
