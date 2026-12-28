"""
dashboard/stats_tables.py: readable tables for the statistical-lens tools. No AI here.

Same idea as dashboard/tables.py: the exact values stay in the tool result; this is the cell formatting,
with headers in words and a one-line takeaway written by code from the tool's own verdict.

  check_change      "Is the change real?"           change, verdict, likely range of the true difference
  check_groups      "Is the gap real?"              each group's rate or average, verdict in the line
  outlier_effect    "With and without unusual values"
  mix_vs_rate       "Mix or rate?"                  each group's share and own value, both effects
  expected_range    "Compared with its normal range"
  calendar_check    "The calendar effect"           per weekday, plus the per-day change in the line
  unusual_points    "Unusual days" (only the flagged ones)
  pareto            "How concentrated"              running share
  correlation       "Do they move together?"
  active_users      "Active per month: new and returning"
  retention_cohort  "Retention by cohort"           % still active k periods later
  funnel            "Funnel"                        step, how many, % of start, % of previous
"""

from core.formatting import even_decimals, format_change, format_period, format_value
from core.naming import filter_words, label, value_text, words
from dashboard.charts import stands_out
from tools.base import ToolResult

STATS_TOOLS = {"check_change", "check_groups", "outlier_effect", "mix_vs_rate", "expected_range", "calendar_check",
               "unusual_points", "pareto", "correlation", "active_users", "retention_cohort", "funnel"}


def _unit(r: ToolResult, context) -> str:
    m = context.metric(r.args.get("metric", "")) if context and r.args.get("metric") else None
    return m.unit if m else ""


def _p(period) -> str:
    return format_period(str(period)[:10]) if period else ""


def stats_table(cid: str, r: ToolResult, context):
    """A SummaryTable for one statistical-lens result, or None for other tools."""
    from dashboard.tables import SummaryTable, plural

    if r.tool not in STATS_TOOLS or r.error or not r.rows:
        return None
    s, unit = r.summary, _unit(r, context)
    metric = words(r.args.get("metric", "")) if r.args.get("metric") else ""

    def table(title, header, rows, numeric, driver="", note=""):
        return SummaryTable(title=title, header=header, rows=rows, numeric=numeric, driver=driver, note=note,
                            sources=[cid])

    if r.tool == "check_change":
        per = "per day" if s.get("per_day_a") is not None else "per date" if s.get("per_date_a") is not None else ""
        diff_unit = "percent" if s.get("rate_a") is not None else unit
        scale = 100 if s.get("rate_a") is not None else 1
        rows = [["Change", f"{format_value(s.get('value_a'), unit)} to {format_value(s.get('value_b'), unit)} "
                           f"({format_change(s.get('pct_change'), 'percent')})"]]
        if s.get("ci_low") is not None:
            rows.append([f"Likely range of the true difference{', ' + per if per else ''} (95%)",
                         f"{format_change(s['ci_low'] * scale, diff_unit)} to {format_change(s['ci_high'] * scale, diff_unit)}"])
        rows += [["Verdict", s.get("verdict", "").capitalize()], ["How it was tested", s.get("method", "")]]
        return table(f"Is the change real? {label(r.args['metric'])}{' (' + filter_words(s['filter']) + ')' if s.get('filter') else ''}, "
                     f"{_p(s.get('period_a'))} vs {_p(s.get('period_b'))}", ["Check", "Result"], rows, [False, False])
    if r.tool == "check_groups":
        rates, unit_name = "rate_pct" in r.columns, label(r.args["unit"])
        what = label(r.args["measure"])
        rows = [[value_text(x["segment"]), format_value(x["units"], "count"),
                 *([format_value(x["cases"], "count"), format_value(x["rate_pct"], "percent")] if rates else [format_value(x["average"])])]
                for x in r.rows]
        header = ["Group", unit_name, "Cases", "Rate"] if rates else ["Group", unit_name, "Average"]
        small = s.get("too_small_to_test") or []
        return table(f"Is the gap real? {what}", header, rows, [False] + [True] * (len(header) - 1),
                     driver=s.get("verdict", "").capitalize() + ".",
                     note=f"Too small to test: {', '.join(value_text(x) for x in small)}." if small else "")
    if r.tool == "outlier_effect":
        rows = [[_p(x["period"]), format_value(x["with_all"], unit), format_value(x["without_unusual"], unit),
                 format_value(x["unusual_rows"], "count")] for x in r.rows]
        rows.append(["Change", format_change(s.get("pct_change_with_all"), "percent"),
                     format_change(s.get("pct_change_without_unusual"), "percent"), ""])
        return table(f"{label(r.args['metric'])} with and without unusual values", ["Period", "All rows",
                     "Without unusual values", "Unusual rows"], rows, [False, True, True, True],
                     driver=s.get("verdict", "").capitalize() + ".")
    if r.tool == "mix_vs_rate":
        dim = label(r.args["dimension"].split(".")[-1])
        top, rest = r.rows[:6], r.rows[6:]
        if len(rest) == 1:
            top, rest = r.rows, []
        effect = lambda x: x.get("total_effect", x["mix_effect"] + x["rate_effect"])
        whole = effect(s) if s.get("mix_effect") is not None else None
        # When the shares hardly moved, one effect column says it all; two would only add a column of zeros.
        split = abs(s.get("mix_effect") or 0) >= 0.1 * abs(whole or 1)
        small = max((abs(effect(x)) for x in r.rows), default=1) < 0.1
        change = lambda v: f"{v:+.3f}" if small and v is not None else format_change(v, unit)
        effects = lambda m, t: [change(m), change(t)] if split else [change(m + t)]
        rows = [[value_text(x["segment"]), format_value(x["share_a_pct"], "share"), format_value(x["share_b_pct"], "share"),
                 format_value(x["rate_a"], unit), format_value(x["rate_b"], unit),
                 *effects(x["mix_effect"], x["rate_effect"])] for x in top]
        if rest:
            total = lambda k: sum(x[k] or 0 for x in rest)
            rows.append([f"Other ({len(rest)})", format_value(total("share_a_pct"), "share"),
                         format_value(total("share_b_pct"), "share"), "", "", *effects(total("mix_effect"), total("rate_effect"))])
        rows.append(["Total", "100%", "100%", format_value(s.get("value_a"), unit), format_value(s.get("value_b"), unit),
                     *effects(s["mix_effect"], s["rate_effect"])])
        for col in (3, 4):
            for row, text in zip(rows, even_decimals(
                    [x[f"rate_{'a' if col == 3 else 'b'}"] for x in top] + ([None] if rest else [])
                    + [s.get(f"value_{'a' if col == 3 else 'b'}")], [row[col] for row in rows])):
                row[col] = text
        if not split:
            first = r.rows[0]
            return table(f"{label(r.args['metric'])}: which {plural(words(r.args['dimension'].split('.')[-1]))} moved it, "
                         f"{_p(s.get('period_a'))} vs {_p(s.get('period_b'))}",
                         [dim, f"Share {_p(s.get('period_a'))}", f"Share {_p(s.get('period_b'))}",
                          _p(s.get("period_a")), _p(s.get("period_b")), "Effect on total"], rows, [False] + [True] * 5,
                         driver=f"{value_text(first['segment'])} moved the total most: {change(effect(first))} of {change(whole)}.",
                         note="The effects add up to the total change.")
        return table(f"{label(r.args['metric'])} by {words(r.args['dimension'].split('.')[-1])}: did the groups change, or "
                     f"their shares?",
                     [dim, f"Share {_p(s.get('period_a'))}", f"Share {_p(s.get('period_b'))}",
                      _p(s.get("period_a")), _p(s.get("period_b")), "From its share", "From its own value"],
                     rows, [False] + [True] * 6, driver=mix_driver(r, unit),
                     note="What each group did to the total: by growing or shrinking, and by its own value changing. "
                          "Together they add up to the change.")
    if r.tool == "expected_range":
        rows = [[_p(x["period"]), format_value(x["value"], unit)] for x in r.rows]
        driver = (f"{_p(s.get('period'))} is {s.get('verdict', '')}: normal is {format_value(s.get('low'), unit)} "
                  f"to {format_value(s.get('high'), unit)}." if s.get("low") is not None else s.get("verdict", ""))
        return table(f"{label(r.args['metric'])} compared with its normal range", ["Period", label(r.args["metric"])],
                     rows, [False, True], driver=driver)
    if r.tool == "calendar_check":
        rows = [[x["weekday"], str(x["days_a"]), str(x["days_b"]), format_value(x["average_a"], unit),
                 format_value(x["average_b"], unit)] for x in r.rows]
        driver = ""
        if s.get("per_day_pct_change") is not None:
            driver = (f"{_p(s.get('period_a'))} had {s['days_a']} days and {_p(s.get('period_b'))} {s['days_b']}. "
                      f"The total changed {format_change(s.get('pct_change'), 'percent')}; per day, "
                      f"{format_change(s.get('per_day_pct_change'), 'percent')}.")
        return table(f"{label(r.args['metric'])}: the calendar effect", ["Weekday", f"Days {_p(s.get('period_a'))}",
                     f"Days {_p(s.get('period_b'))}", f"Average {_p(s.get('period_a'))}", f"Average {_p(s.get('period_b'))}"],
                     rows, [False, True, True, True, True], driver=driver)
    if r.tool == "unusual_points":
        flagged = [x for x in r.rows if x.get("unusual")]
        g = r.args.get("grain", "")
        rows = [[format_period(str(x["period"])[:10], g), format_value(x["value"], unit),
                 format_value(x["typical"], unit), x["direction"]] for x in flagged[:12]] or [["None", "", "", ""]]
        return table(f"Unusual {g}s in {metric}", [g.title() or "Period", label(r.args["metric"]), "Typical", "Direction"],
                     rows, [False, True, True, False],
                     driver=f"{s.get('unusual_points', 0)} of {s.get('points', 0)} {g}s stand out from their own recent past.")
    if r.tool == "pareto":
        rows = [[str(x["rank"]), value_text(x["segment"]), format_value(x["value"], unit),
                 format_value(x["share_pct"], "share"), format_value(x["cumulative_share_pct"], "share")] for x in r.rows[:12]]
        return table(f"How concentrated {metric} is, by {words(r.args['dimension'].split('.')[-1])}, {_p(s.get('period'))}",
                     ["Rank", label(r.args["dimension"].split(".")[-1]), label(r.args["metric"]), "Share", "Running share"],
                     rows, [True, False, True, True, True],
                     driver=f"{s.get('segments_for_80pct')} of {s.get('segments')} make up 80% of the total.")
    if r.tool == "correlation":
        x, y = r.args["metric_x"], r.args["metric_y"]
        ux = context.metric(x).unit if context and context.metric(x) else ""
        uy = context.metric(y).unit if context and context.metric(y) else ""
        key = r.args.get("dimension") or r.args.get("grain") or "key"
        rows = [[value_text(_p(v["key"]) if r.args.get("grain") else v["key"]), format_value(v[x], ux),
                 format_value(v[y], uy)] for v in r.rows[:12]]
        return table(f"Do {words(x)} and {words(y)} move together?", [label(key.split(".")[-1]), label(x), label(y)],
                     rows, [False, True, True],
                     driver=f"{(s.get('strength') or '').split(' (')[0].capitalize()} link; {s.get('verdict', '')}. "
                            f"Moving together is not proof that one causes the other.")
    if r.tool == "active_users":
        rows = [[format_period(str(x["period"])[:10], r.args.get("grain", "")), format_value(x["active"], "count"),
                 format_value(x["new"], "count"), format_value(x["returning"], "count")] for x in r.rows[-12:]]
        return table(f"Active per {r.args.get('grain', 'period')}: new and returning", [r.args.get("grain", "Period").title(),
                     "Active", "New", "Returning"], rows, [False, True, True, True])
    if r.tool == "retention_cohort":
        ks = [c for c in r.columns if c.startswith("after_")]
        g = r.args.get("grain", "month")
        rows = [[format_period(x["cohort"], g if g == "month" else "week"), format_value(x["size"], "count")]
                + ["" if x.get(k) is None else format_value(x[k], "share") for k in ks] for x in r.rows[-12:]]
        driver = (f"Weakest cohort: {format_period(s['worst_cohort'], g)}, {format_value(s['worst_after_1_pct'], 'share')} "
                  f"still active after one {g} (average {format_value(s.get('average_after_1_pct'), 'share')})."
                  if s.get("worst_cohort") else "")
        return table(f"Retention by cohort (share still active after each {g})", ["Started", "Size"]
                     + [f"After {k.split('_')[1]}" for k in ks], rows, [False] + [True] * (len(ks) + 1), driver=driver,
                     note="Empty cells: the data ends before that point. The first cohort also holds everyone "
                          "already active when the data starts.")
    if r.tool == "funnel":
        rows = [[value_text(x["step"]), format_value(x["entities"], "count"), format_value(x["pct_of_start"], "share"),
                 format_value(x["pct_of_previous"], "share")] for x in r.rows]
        return table("Funnel", ["Step", "How many", "% of start", "% of previous step"], rows,
                     [False, True, True, True],
                     driver=f"{format_value(s.get('overall_conversion_pct'), 'share')} reach the last step; the biggest "
                            f"drop is before '{s.get('biggest_drop_before')}'.")
    return None


CAUSE_ROWS, METRIC_ROWS = 6, 7
OTHER_DATES = "Unusually quiet or busy days"


def cause_tables(cid: str, r: ToolResult, context, cited: list[float]) -> list:
    """
    The parts of a cause scan (find_causes) that a finding uses: the groups, the other metrics, the unusual
    days or the unusual stretches on other dates. Which ones is decided by the numbers it cites; with none of them cited, the groups.
    """
    return [make(cid, r, context) for make in cause_parts(r, cited)]


def cause_parts(r: ToolResult, cited: list[float]) -> list:
    """The table makers for the parts of a cause scan that the cited numbers come from."""
    from core.provenance import close_enough, numbers_in
    if r.error:
        return []
    s = r.summary
    parts = [(groups_table, r.rows), (metrics_table, s.get("other_metrics") or []), (days_table, s.get("unusual_days") or []),
             (dates_table, [{k: v for k, v in e.items() if k != "stages"} for e in s.get("unusual_on_other_dates") or []]),
             (stages_table, [x for e in staged_events(r) for x in e["stages"]])]
    overall = numbers_in({k: v for k, v in s.items() if not isinstance(v, list)})
    special = [v for v in cited if not any(close_enough(v, o) for o in overall)]
    used = [make for make, rows in parts if rows and any(close_enough(v, n) for v in special for n in numbers_in(rows))]
    if stages_table in used:   # the test first: a slide has room for one table; the event it tests goes under it
        return [stages_table, dates_table]
    return used[:2] or ([groups_table] if r.rows else [])


def dates_table(cid: str, r: ToolResult, context):
    """The stretches of quiet or busy days on the other dates of the same records: deliveries during a strike."""
    from dashboard.tables import SummaryTable, date_words
    events = r.summary["unusual_on_other_dates"]
    rows = [[label(date_words(e["date_column"])), _p(e["from"]), _p(e["to"]), format_value(e["rows"], "count"),
             format_value(e["typical"], "count")] for e in events]
    tables = {e["date_column"].split(".")[0] for e in events}
    counted = label(words(tables.pop())) if len(tables) == 1 else "Rows"
    return SummaryTable(title=OTHER_DATES, header=["Counted by", "From", "To", counted, "Normally"], rows=rows,
                        numeric=[False, False, False, True, True], sources=[cid], note="The data shows that something happened, not what.")


def staged_events(r: ToolResult) -> list[dict]:
    """The events that were tested, strongest first."""
    events = [e for e in r.summary.get("unusual_on_other_dates") or [] if e.get("stages")]
    return sorted(events, key=lambda e: e.get("explained_pct") or 0, reverse=True)


def stages_table(cid: str, r: ToolResult, context):
    """The test of an event: the rows that were finished, under way or not yet started when it began, in both periods."""
    from dashboard.tables import SummaryTable
    event = staged_events(r)[0]
    a, b = _p(r.summary.get("period_a")), _p(r.summary.get("period_b"))
    before, began = (format_period(d, "date") for d in event["cut_at"])
    what = words(event["date_column"].split(".")[0])
    part = value_text(" or ".join(str(v) for f in (r.args.get("filters") or {}).values() for v in (f if isinstance(f, (list, tuple)) else [f])))
    shares = "share_b_pct" in event["stages"][0]
    header = [f"{label(what)} on that day", a, b] + ([f"{part} share {a}", f"{part} share {b}"] if shares else [])
    rows = [[x["stage"], format_value(x["value_a"], "count"), format_value(x["value_b"], "count")]
            + ([format_value(x["share_a_pct"], "percent"), format_value(x["share_b_pct"], "percent")] if shares else [])
            for x in event["stages"]]
    return SummaryTable(title=f"{part + ' ' if part else ''}{what} by where they stood on {began}", header=header, rows=rows,
                        numeric=[False] + [True] * (len(header) - 1), sources=[cid],
                        note=f"{a} is cut on {before}, the same day of the month.")


def mix_driver(r: ToolResult, unit: str) -> str:
    """
    'Late did the most: it grew from 4% to 12% and its own value went from 2.52 to 2.18. Together that explains
    80% of the fall.' Both halves are said, so a shift in shares never hides that a group itself got worse.
    """
    s = r.summary
    # Only a group on the side of the change can explain it; the largest group often just mirrors it.
    top = max(r.rows, key=lambda x: x.get("explained_pct") or 0)
    grew = "grew" if top["share_b_pct"] >= top["share_a_pct"] else "shrank"
    text = (f"{value_text(top['segment'])} did the most: it {grew} from {format_value(top['share_a_pct'], 'share')} to "
            f"{format_value(top['share_b_pct'], 'share')} of the total")
    if top["rate_a"] is not None and top["rate_b"] is not None:
        text += f", and its own value went from {format_value(top['rate_a'], unit)} to {format_value(top['rate_b'], unit)}"
    if top.get("explained_pct"):
        way = "fall" if (s.get("change") or 0) < 0 else "rise"
        text += f". Together that explains {min(100, round(top['explained_pct']))}% of the {way}"
    return text + "."


def group_label(row: dict) -> str:
    """'Late (delivery result)', or the days for a row about unusual days."""
    if row["factor"] == "unusual_days":
        days = [_p(d.strip()) for d in str(row["group"]).split(",")]
        return "Unusual days: " + (", ".join(days) if len(days) < 3 else f"{days[0]} and {len(days) - 1} more")
    return f"{value_text(row['group'])} ({words(row['factor'])})"


def groups_table(cid: str, r: ToolResult, context):
    """What the change would have been without each of the strongest groups."""
    from dashboard.tables import SummaryTable
    s, unit = r.summary, _unit(r, context)
    percent = s.get("change_without_is") == "% change"
    whole = s.get("pct_change") if percent else s.get("change")
    change = lambda v: format_change(v, "percent" if percent else unit)
    best = r.rows[0]
    others = sorted((x for x in r.rows[1:] if stands_out(x)), key=lambda x: x["explained_pct"], reverse=True)
    top = [best, *others][:CAUSE_ROWS]
    first = ["Nothing", "", "", format_value(s["value_a"], unit), format_value(s["value_b"], unit), change(whole), ""]
    rows = [first] + [[group_label(x), format_value(x["share_a_pct"], "share"), format_value(x["share_b_pct"], "share"),
                       format_value(x["value_a"], unit) if x["value_a"] is not None else "",
                       format_value(x["value_b"], unit) if x["value_b"] is not None else "",
                       change(x["change_without"]), format_value(x["explained_pct"], "share")] for x in top]
    for col, values in ((3, [s["value_a"]] + [x["value_a"] for x in top]), (4, [s["value_b"]] + [x["value_b"] for x in top]),
                        (5, [whole] + [x["change_without"] for x in top])):
        for row, text in zip(rows, even_decimals(values, [row[col] for row in rows], signed=col == 5)):
            row[col] = text
    name = words(r.args["metric"]) + (f" ({filter_words(s['filter'])} only)" if s.get("filter") else "")
    a, b = _p(s.get("period_a")), _p(s.get("period_b"))
    return SummaryTable(
        title=f"Change in {name} without each group, {a} vs {b}",
        header=["Left out", f"Share {a}", f"Share {b}", a, b, "Change without it", "Explains"], rows=rows,
        numeric=[False] + [True] * 6, sources=[cid],
        driver=f"Leaving out {group_label(best)}, the change is {rows[1][5]} instead of {rows[0][5]}.",
        note="Groups overlap, so what they explain doesn't add up to 100%. Big groups that moved like all the others are left out.")


def metrics_table(cid: str, r: ToolResult, context):
    """How the other metrics moved between the same periods."""
    from dashboard.tables import SummaryTable
    s = r.summary
    a, b = _p(s.get("period_a")), _p(s.get("period_b"))
    unit = lambda name: (context.metric(name).unit or "") if context and context.metric(name) else ""
    rows = [[label(m["metric"]), format_value(m["value_a"], unit(m["metric"])), format_value(m["value_b"], unit(m["metric"])),
             format_change(m["pct_change"], "percent"),
             "" if m["usual_move_pct"] is None else format_value(m["usual_move_pct"], "percent")]
            for m in s["other_metrics"][:METRIC_ROWS]]
    return SummaryTable(title=f"What else moved, {a} vs {b}", header=["Metric", a, b, "Change", "Usual monthly move"],
                        rows=rows, numeric=[False] + [True] * 4, sources=[cid])


def days_table(cid: str, r: ToolResult, context):
    """The days with far more or fewer rows than usual."""
    from dashboard.tables import SummaryTable
    metric = context.metric(r.args["metric"]) if context else None
    what = label(metric.table) if metric else "Rows"
    rows = [[_p(d["day"]), format_value(d["rows"], "count"), format_value(round(d["typical"]), "count"),
             f"{d['times_typical']:.1f}x"] for d in r.summary["unusual_days"]]
    return SummaryTable(title=f"Days with unusual volume ({what.lower()})", header=["Day", what, "Same weekday, typical", "Times typical"],
                        rows=rows, numeric=[False, True, True, True], sources=[cid],
                        note="The data shows that the day was unusual, not why.")
