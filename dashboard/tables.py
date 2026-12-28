"""
dashboard/tables.py: tables written for people. No AI here.

Tool results keep exact numbers (-8686220.6) because code checks findings
against them. People should never have to read that. This file turns a tool
result into the same rows with every number written the way the report writes
it (-8.69M, 9,203, -6.3%), using one formatter (core/formatting.py).

  formatted_rows()  a tool result's rows, every number formatted, for the app's tables
  finding_tables()  one or two small tables per finding, laid out like a
                    spreadsheet summary, with a plain-English driver line
  table_html()      such a table as real HTML that pastes cleanly into Docs,
                    Sheets and PowerPoint

Analogy: the exact values stay in the cells; this is the cell formatting.
"""

import re
from dataclasses import dataclass, field
from html import escape

from core.headers import column_header, is_fraction
from core.provenance import places
from core.naming import filter_words, is_abbreviation, label, learn, value_text, words
from core.formatting import even_decimals, format_change, format_period, format_pts, format_value
from dashboard.charts import MONTH, small_decimals
from schemas.context import DatasetContext
from tools.base import ToolResult, pct_change
from tools.generic import parts_of_total

COUNT_COLUMNS = {"row_count", "rows_a", "rows_b", "rows", "n", "count_a", "count_b"}


def is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def metric_unit(result: ToolResult, context: DatasetContext | None) -> str:
    """The unit of the metric a result is about (currency, count, ...), or '' if unknown."""
    name = result.args.get("metric") or result.args.get("total_metric") or ""
    metric = context.metric(name) if context else None
    return metric.unit if metric else ""


def column_unit(column: str, result: ToolResult, context: DatasetContext | None, row: dict) -> str:
    """How to write a number in this column: a percent, a count, or the metric's own unit."""
    if "pct" in column or column.endswith("%"):
        return "percent"
    if is_fraction(result, column):
        return "fraction"
    if column in COUNT_COLUMNS:
        return "count"
    if result.tool == "decompose_metric" and column in ("value_a", "value_b"):
        # the count row is a count; the "per" row is in the total metric's unit
        count_metric = result.args.get("count_metric")
        if row.get("component") == count_metric:
            return "count"
    return metric_unit(result, context)


def formatted_rows(result: ToolResult, context: DatasetContext | None = None,
                   rows: list[dict] | None = None) -> list[dict]:
    """The result's rows (or the rows given) with every number formatted for reading."""
    out = []
    for row in result.rows if rows is None else rows:
        new = {}
        for column, value in row.items():
            if isinstance(value, bool):
                new[column] = "yes" if value else ""
            elif is_number(value) and column.endswith("_pts"):
                new[column] = format_pts(value)
            elif is_number(value):
                unit = column_unit(column, result, context, row)
                writer = format_change if ("change" in column or "effect" in column) else format_value
                new[column] = writer(value, unit)
            else:
                new[column] = "" if value is None else value
        out.append(new)
    return out


# ---------------------------------------------------------------------------
# One readable table per finding, the way an analyst builds it in Sheets
#
#   Metric             Oct     Nov     Change   %
#   Revenue            87.7M   81.8M   -5.87M   -6.7%
#   Orders             9,203   8,635   -568     -6.2%
#   Revenue per order  9,530   9,477   -53      -0.6%
#
#   "92% of the drop came from fewer orders and 8% from a lower revenue per order."
#
# Every value comes from the tool results the finding cites. Code works out
# the change columns and writes the driver line from the numbers, so nothing
# here was typed by Claude. The ids (t2, t6) go in a "Show sources" section.
# ---------------------------------------------------------------------------

BREAKDOWN_ROWS = 6   # segments shown in a breakdown table; the rest are in the sources
LIST_ROWS = 12       # rows shown for a trend or a top-N list
LIST_COLUMNS = 6     # columns shown for a custom query, unless the finding cites more


@dataclass
class SummaryTable:
    """A small table for people: header, formatted rows, and a plain-English line under it."""

    title: str
    header: list[str]
    rows: list[list[str]]
    numeric: list[bool]                 # per column: right-align numbers
    driver: str = ""                    # the one-line takeaway, written by code
    note: str = ""                      # e.g. "Top 6 of 14 segments."
    sources: list[str] = field(default_factory=list)   # tool call ids it was built from
    kind: str = ""                      # "losses" / "gains" tables are drawn side by side


def humanize(name: str) -> str:
    """avg_order_value -> Avg order value, mrr -> MRR (abbreviations stay in capitals, see core/naming.py)."""
    return label(name)


def count_noun(count_metric: str) -> str:
    """order_count -> orders, num_users -> users, sessions -> sessions."""
    stem = count_metric.lower()
    for affix in ("_count", "count_", "num_", "n_", "_total", "total_"):
        stem = stem.replace(affix, "")
    stem = stem.replace("_", " ").strip() or "rows"
    return stem if stem.endswith("s") else stem + "s"


def period_labels(a: str, b: str) -> tuple[str, str]:
    """'2026-10', '2026-11' -> 'Oct 2026', 'Nov 2026' (always with the year, as people write it)."""
    return format_period(a), format_period(b)


def cited_ids(finding) -> list[str]:
    """The tool call ids a finding cites, in the order it first cites them."""
    seen = []
    for ref in finding.numbers:
        seen += [s for s in ref.sources if s not in seen]
    return seen


def comparison_row(label: str, a, b, unit: str) -> list[str]:
    change = None if a is None or b is None else b - a
    pct = pct_change(a, b)
    return [label, format_value(a, unit), format_value(b, unit), format_change(change, unit), format_change(pct, "percent")]


def effect_phrase(pts: float) -> str:
    """An effect on the total, in % of the starting total: -6.2 -> 'cut it by 6.2%', 0.3 -> 'added 0.3%'."""
    if pts is None:
        return "made no measurable difference"
    if abs(pts) < 0.05:
        return "made almost no difference"
    return f"cut it by {abs(pts):.1f}%" if pts < 0 else f"added {pts:.1f}%"


def share_text(pct) -> str:
    """95.37 -> '95%', 3.2 -> '3%', 0.4 -> 'under 1%'."""
    if pct is None:
        return "n/a"
    return "under 1%" if pct < 1 else f"{pct:.0f}%"


def moved(pct: float | None) -> str:
    """-6.7 -> 'fell 6.7%', 4.0 -> 'grew 4.0%'."""
    if pct is None:
        return "changed"
    if abs(pct) < 0.05:
        return "was flat"
    return f"fell {abs(pct):.1f}%" if pct < 0 else f"grew {pct:.1f}%"


def scope(result: ToolResult) -> str:
    """'Within city = Pune, ' when the result is about a slice of the data."""
    filters = result.args.get("filters") or {}
    if not filters:
        return ""
    values = [v if isinstance(v, str) else " and ".join(map(str, v)) for v in filters.values()]
    return f"Within {', '.join(values)}, "


def decompose_driver(result: ToolResult, context) -> str:
    """
    As % of the starting total, so the parts add up to the headline %:
    'Revenue fell 6.7%: fewer orders cut it by 6.2% and a lower revenue per order cut it by 0.5%.'
    """
    s, rows = result.summary, result.rows
    if not rows or not s.get("total_change"):
        return ""
    count_metric, total_metric = result.args.get("count_metric", ""), result.args.get("total_metric", "")
    noun = count_noun(count_metric)
    per = f"{words(total_metric)} per {noun.rstrip('s')}"
    fewer = "fewer" if (rows[0]["value_b"] or 0) < (rows[0]["value_a"] or 0) else "more"
    lower = "a lower" if (rows[1]["value_b"] or 0) < (rows[1]["value_a"] or 0) else "a higher"
    c_pts, a_pts = s.get("count_effect_pts"), s.get("average_effect_pts")
    joiner = " and " if (c_pts or 0) * (a_pts or 0) >= 0 else ", while "
    text = (f"{humanize(total_metric)} {moved(s.get('pct_change'))}: {fewer} {noun} {effect_phrase(c_pts)}"
            f"{joiner}{lower} {per} {effect_phrase(a_pts)}.")
    return scope(result) + (lower_first(text) if scope(result) else text)


def comparison_table(ids: list[str], results: dict[str, ToolResult], context) -> SummaryTable | None:
    """Metric | Oct | Nov | Change | % from the cited compare_periods and decompose_metric results."""
    picked = [(cid, results[cid]) for cid in ids
              if results[cid].tool in ("compare_periods", "decompose_metric") and results[cid].summary]
    if not picked:
        return None
    pair = (picked[0][1].args["period_a"], picked[0][1].args["period_b"])
    rows, labels, sources, driver = [], set(), [], ""

    def add(label, a, b, unit, cid):
        if label not in labels:
            labels.add(label)
            rows.append(comparison_row(label, a, b, unit))
        if cid not in sources:
            sources.append(cid)

    for cid, r in picked:
        if (r.args["period_a"], r.args["period_b"]) != pair:
            continue   # a different pair of periods belongs in its own table, not mixed in here
        if r.tool == "compare_periods":
            part = f" ({filter_words(r.summary['filter'])})" if r.summary.get("filter") else ""   # late orders are not all orders
            add(humanize(r.args["metric"]) + part, r.summary["value_a"], r.summary["value_b"], r.summary.get("unit", ""), cid)
        else:
            total, count = r.args["total_metric"], r.args["count_metric"]
            unit = metric_unit(r, context)
            add(humanize(total), r.summary["total_a"], r.summary["total_b"], unit, cid)
            add(humanize(count_noun(count)), r.rows[0]["value_a"], r.rows[0]["value_b"], "count", cid)
            add(f"{humanize(total)} per {count_noun(count).rstrip('s')}", r.rows[1]["value_a"], r.rows[1]["value_b"],
                unit, cid)
            driver = driver or decompose_driver(r, context)
    a, b = period_labels(*pair)
    return SummaryTable(title=f"{a} vs {b}", header=["Metric", a, b, "Change", "%"], rows=rows,
                        numeric=[False, True, True, True, True], driver=driver, sources=sources)


def lower_first(text: str) -> str:
    """'Revenue fell' -> 'revenue fell' after 'Within Pune, ', but 'MRR fell' stays 'MRR fell'."""
    first = text.split(" ", 1)[0]
    return text if is_abbreviation(first.strip(".,;:")) else text[:1].lower() + text[1:]


def plural(dim: str) -> str:
    """'city' -> 'cities', 'category' -> 'categories', 'delivery partner' -> 'delivery partners'."""
    dim = words(dim)
    if dim.split()[-1:] and is_abbreviation(dim.split()[-1]):
        return dim + "s"   # SKU -> SKUs
    if dim.endswith("y") and not dim.endswith(("ay", "ey", "oy", "uy")):
        return dim[:-1] + "ies"
    return dim if dim.endswith("s") else dim + "s"


def breakdown_driver(r: ToolResult, context) -> str:
    """
    The story of a breakdown, written by code, the way an analyst says it:
      'Revenue fell 6.4% (-5.62M). Of the revenue lost, 95% came from Pune; growth
       in other cities made back 38% of the losses. Without Pune, revenue would
       have grown 4.2%.'
    Losses and gains are split on their own, so each adds up to 100% and the
    reader never sees '149% of the change'.
    """
    s = r.summary
    if not r.rows:
        return ""
    unit = metric_unit(r, context)
    metric = humanize(r.args["metric"])
    dim = words(r.args["dimension"].split(".")[-1])
    if s.get("top_contribution_pts") is None:   # not additive (an average): name the biggest mover only
        top = r.rows[0]
        if s.get("biggest_effect_segment") is None:
            return (f"{scope(r)}{words(r.args['metric']) if scope(r) else metric} moved most in "
                    f"{value_text(top['segment'])} ({format_change(top['pct_change'], 'percent')}).")
        effect = effect_text(s["biggest_effect"], r, unit)
        before, after = overall_texts(r, unit)
        lead = f"{metric} went from {before} to {after}."
        return ((scope(r) + lower_first(lead) if scope(r) else lead)
                + f" {value_text(top['segment'])} moved it most ({effect}).")
    total = s.get("total_pct_change")
    lead = f"{metric} {moved(total)}"
    if s.get("total_change"):
        lead += f" ({format_change(s['total_change'], unit)})"
    lead += "."
    if scope(r):
        lead = scope(r) + lower_first(lead)
    if s.get("segments") == 1:
        return f"{lead} All of it sits in {s['top_segment']}, the only {dim} in this slice of the data."

    fell = (s.get("total_change") or 0) < 0
    side, other = ("losses", "gains") if fell else ("gains", "losses")
    rows = [row for row in r.rows if row.get(f"share_of_{side}_pct") is not None]
    if not rows:
        return lead
    word = words(r.args["metric"])
    first = rows[0]
    if len(rows) == 1:
        text = f"{lead} All of the {word} {'lost' if fell else 'gained'} came from {first['segment']}"
    else:
        text = (f"{lead} Of the {word} {'lost' if fell else 'gained'}, "
                f"{share_text(first[f'share_of_{side}_pct'])} came from {first['segment']}")
        if first[f"share_of_{side}_pct"] < 80 and len(rows) > 1:
            text += f" and {share_text(rows[1][f'share_of_{side}_pct'])} from {rows[1]['segment']}"
    offset = s.get("gains_offset_losses_pct") if fell else s.get("losses_offset_gains_pct")
    if offset:
        verb = "growth in other" if fell else "falls in other"
        back = "made back" if fell else "took back"
        text += f"; {verb} {plural(dim)} {back} {share_text(offset)} of the {side}."
    else:
        text += f". Every {dim} {'fell' if fell else 'grew'}."
    without = s.get("pct_change_without_top")
    opposite = (s.get("top_contribution_pts") or 0) * (s.get("others_contribution_pts") or 0) < 0
    if opposite and without is not None and s.get("top_segment") == first["segment"]:
        verb = "grown" if without > 0 else "fallen"
        text += f" Without {first['segment']}, {word} would have {verb} {abs(without):.1f}%."
    top_row = r.rows[0]
    if "volume_effect" in top_row and top_row["change"]:
        noun = count_noun(s.get("count_metric", "rows"))
        vol, val = top_row["volume_effect"], top_row["value_effect"]
        main = f"volume ({'fewer' if vol < 0 else 'more'} {noun}, {format_change(vol, unit)})"
        rest = f"value per {noun.rstrip('s')} ({format_change(val, unit)})"
        if abs(val) > abs(vol):
            main, rest = rest, main
        text += f" Most of {top_row['segment']}'s change came from {main} rather than {rest}."
    return text


def other_label(n: int, dim: str) -> str:
    return f"Other ({n} {plural(dim) if n != 1 else words(dim)})"


def overall_texts(r: ToolResult, unit: str) -> list[str]:
    """The overall average before and after, with the same number of decimals ('4.11', '3.90')."""
    values = [r.summary.get("overall_a"), r.summary.get("overall_b")]
    return even_decimals(values, [format_value(v, unit) for v in values])


def effect_text(value: float | None, r: ToolResult, unit: str) -> str:
    """A segment's effect on an average, with one more decimal when all of them are small (-0.071, not -0.07)."""
    if value is None:
        return ""
    places = small_decimals([row.get("effect_on_total") for row in r.rows], unit)
    return f"{value:+.{places}f}" if places else format_change(value, unit)


def average_table(cid: str, r: ToolResult, context) -> SummaryTable:
    """
    An average per segment, ranked by what each segment did to the overall value:
      State   Oct 2017   Nov 2017   Change   Rows Nov   Effect on total
      RJ      3.93       3.47       -0.46    1,012      -0.071
    The Total row closes the table: the effects add up to the change of the average.
    """
    unit, s = metric_unit(r, context), r.summary
    a, b = period_labels(r.args["period_a"], r.args["period_b"])
    dim = humanize(r.args["dimension"].split(".")[-1])
    ranked = "effect_on_total" in r.columns
    shown = r.rows[:BREAKDOWN_ROWS - 1] if r.row_count > BREAKDOWN_ROWS else r.rows
    noun = label(words(context.metric(r.args["metric"]).table)) if context and context.metric(r.args["metric"]) else "Rows"
    rows = [[value_text(x["segment"]), format_value(x["value_a"], unit), format_value(x["value_b"], unit),
             format_change(x["change"], unit), format_value(x["rows_b"] or 0, "count"),
             *([effect_text(x["effect_on_total"], r, unit)] if ranked else [])] for x in shown]
    for col, key in ((1, "a"), (2, "b")):   # 4.11 and 3.90, not 4.11 and 3.9
        for row, text in zip(rows, even_decimals([x[f"value_{key}"] for x in shown], [row[col] for row in rows])):
            row[col] = text
    before, after = overall_texts(r, unit)
    left = r.row_count - len(shown)
    if ranked and s.get("total_change") is not None:
        if left > 0:
            rest = s["total_change"] - sum(x["effect_on_total"] for x in shown)
            rows.append([other_label(left, dim), "", "", "", "", effect_text(rest, r, unit)])
        rows.append(["Total", before, after,
                     format_change(s["total_change"], unit), "", effect_text(s["total_change"], r, unit)])
    note = ("Effect on total = what each one did to the overall value, through its size and its own change. The effects "
            "add up to the total change." if ranked else "")
    return SummaryTable(title=breakdown_title(r), header=[dim, a, b, "Change", f"{noun} {b}", *(["Effect on total"] if ranked else [])],
                        rows=rows, numeric=[False] + [True] * (5 if ranked else 4), driver=breakdown_driver(r, context),
                        note=note, sources=[cid])


def breakdown_title(r: ToolResult) -> str:
    """'Revenue by city (region North)'."""
    title = f"{humanize(r.args['metric'])} by {words(r.args['dimension'].split('.')[-1])}"
    return title + (f" ({filter_words(r.summary['filter'])})" if r.summary.get("filter") else "")


def breakdown_table(cid: str, r: ToolResult, context) -> SummaryTable:
    """
    Segment | Oct 2026 | Nov 2026 | Change | % change | Effect on total, biggest movers first.
    When segments are left out, an "Other (n cities)" row keeps the rows adding up to the Total.
    """
    if "contribution_pts" not in r.columns:
        return average_table(cid, r, context)
    unit = metric_unit(r, context)
    a, b = period_labels(r.args["period_a"], r.args["period_b"])
    dim = humanize(r.args["dimension"].split(".")[-1])
    effect = any(row.get("contribution_pts") is not None for row in r.rows)
    header = [dim, a, b, "Change", "% change"] + (["Effect on total"] if effect else [])
    total_known = effect and r.summary.get("total_a") is not None
    shown = r.rows[:BREAKDOWN_ROWS - 1] if total_known and r.row_count > BREAKDOWN_ROWS else r.rows[:BREAKDOWN_ROWS]
    rows = []
    for row in shown:
        cells = [value_text(row["segment"]), format_value(row["value_a"], unit), format_value(row["value_b"], unit),
                 format_change(row["change"], unit), format_change(row["pct_change"], "percent")]
        if effect:
            cells.append(format_pts(row.get("contribution_pts")))
        rows.append(cells)
    if total_known:
        s = r.summary
        left = r.row_count - len(shown)
        if left > 0:
            oa = s["total_a"] - sum(row["value_a"] or 0 for row in shown)
            ob = s["total_b"] - sum(row["value_b"] or 0 for row in shown)
            rows.append([other_label(left, dim), format_value(oa, unit), format_value(ob, unit),
                         format_change(ob - oa, unit), format_change(pct_change(oa, ob), "percent"),
                         format_pts(round((ob - oa) / s["total_a"] * 100, 2) if s["total_a"] else None)])
        rows.append(["Total", format_value(s["total_a"], unit), format_value(s["total_b"], unit),
                     format_change(s["total_change"], unit), format_change(s["total_pct_change"], "percent"),
                     format_pts(s["total_pct_change"])])
    note = ""
    if effect:
        note = ("Effect on total = each segment's change as a % of the starting total, so the rows add up to the "
                "total % change.")
    return SummaryTable(title=breakdown_title(r), header=header, rows=rows, numeric=[False] + [True] * (len(header) - 1),
                        driver=breakdown_driver(r, context), note=note, sources=[cid])


def split_table(cid: str, r: ToolResult, context, side: str) -> SummaryTable | None:
    """
    "Where the losses came from" or "Where the gains came from".
      City      Change    Share of losses
      Pune      -8.69M    95%
      Chennai   -292K     3%
      Delhi     -131K     1%
      Total     -9.11M    100%
    Only the segments that moved that way, so the shares always add up to 100%.
    """
    s = r.summary
    key = f"share_of_{side}_pct"
    gross = s.get("gross_loss" if side == "losses" else "gross_gain")
    rows_in = [row for row in r.rows if row.get(key) is not None]
    if not rows_in or not gross:
        return None
    unit = metric_unit(r, context)
    dim = humanize(r.args["dimension"].split(".")[-1])
    count = s.get("falling_segments" if side == "losses" else "growing_segments", len(rows_in))
    shown = rows_in[:BREAKDOWN_ROWS - 1] if count > BREAKDOWN_ROWS else rows_in[:BREAKDOWN_ROWS]
    sign = -1 if side == "losses" else 1
    rows = [[value_text(row["segment"]), format_change(row["change"], unit), share_text(row[key])] for row in shown]
    left = count - len(shown)
    if left > 0:
        rest = gross - sum(abs(row["change"]) for row in shown)
        rows.append([other_label(left, dim), format_change(sign * rest, unit), share_text(rest / gross * 100)])
    rows.append(["Total", format_change(sign * gross, unit), "100%"])
    word = "lost" if side == "losses" else "gained"
    a, b = period_labels(r.args["period_a"], r.args["period_b"])
    return SummaryTable(title=f"Where the {side} came from", header=[dim, "Change", f"Share of {side}"],
                        rows=rows, numeric=[False, True, True], sources=[cid], kind=side,
                        note=f"{label(plural(words(r.args['dimension'].split('.')[-1])))} whose {words(r.args['metric'])} "
                             f"{'fell' if side == 'losses' else 'grew'}, {a} to {b}; share of all {words(r.args['metric'])} {word}.")


SUMMARY_FROM = 6   # a trend with more points than this gets a summary table, not a list


def trend_table(cid: str, r: ToolResult, context) -> SummaryTable | None:
    """
    A trend as the three or four rows a reader wants, not a list of near-identical numbers:
                      Week                   Sessions   Change
      Start           5–11 Oct 2026          194K
      Biggest move    19–25 Oct 2026         183K       -5.7% vs week before
      Latest          30 Nov – 6 Dec 2026    182K       -6.2% vs start
    Peak and low are added when they are not already the start or the latest.
    The chart above it shows every period.
    """
    s = r.summary
    if not s.get("first_period") or not s.get("biggest_move_period"):
        return None
    partial = set(s.get("partial_periods_left_out", []))
    points = [row for row in r.rows if row.get("period") not in partial and is_number(row.get("value"))]
    if len(points) <= SUMMARY_FROM:
        return None
    unit, g = metric_unit(r, context), r.args.get("grain", "")
    value_of = {str(row["period"]): row["value"] for row in points}
    start = s["first_value"]
    picks = [("Start", s["first_period"], "")]
    for name, period in (("Peak", s.get("peak_period")), ("Low", s.get("low_period"))):
        if period and str(period) not in (str(s["first_period"]), str(s["last_period"])):
            picks.append((name, period, "start"))
    picks.append(("Biggest move", s["biggest_move_period"], "previous"))
    picks.append(("Latest", s["last_period"], "start"))
    order = {str(row["period"]): i for i, row in enumerate(points)}
    merged: dict[str, list] = {}
    for name, period, against in picks:
        key = str(period)
        if key in merged:
            merged[key][0] += f" ({name.lower()})"
            if against == "previous":
                merged[key][2] = "previous"
            continue
        merged[key] = [name, period, against]
    grain_word = {"week": "week", "day": "day", "month": "month"}.get(g, "period")
    rows = []
    for key in sorted(merged, key=lambda k: order.get(k, 0)):
        name, period, against = merged[key]
        value = value_of.get(key)
        if against == "previous":
            change = f"{format_change(s.get('biggest_move_pct'), 'percent')} vs {grain_word} before"
        elif against == "start":
            change = f"{format_change(pct_change(start, value), 'percent')} vs start"
        else:
            change = ""
        rows.append([name, format_period(period, g), format_value(value, unit), change])
    header = ["", label(grain_word), humanize(r.args["metric"]), "Change"]
    return SummaryTable(title=f"{humanize(r.args['metric'])} per {grain_word}", header=header, rows=rows,
                        numeric=[False, False, True, True], sources=[cid], driver=list_driver(r, context),
                        note=f"Every {grain_word} is in the chart."
                             + (" Part-covered periods at the edges are left out." if partial else ""))


PERIOD_WORDS = ("period", "window", "month", "week", "date", "year", "quarter", "when", "before", "after", "phase")
NOT_ADDITIVE = ("avg", "average", "mean", "rate", "pct", "percent", "share", "ratio", "median", "per_")


def _period_order(values: list[str]) -> list[str]:
    """Two period labels in time order: 'Before ...' first, otherwise dates or text sorted."""
    low = [str(v).lower() for v in values]
    if any(x.startswith(("before", "pre", "earlier", "previous")) for x in low):
        return sorted(values, key=lambda v: 0 if str(v).lower().startswith(("before", "pre", "earlier", "previous")) else 1)
    return sorted(values, key=str)


def pivot_table(cid: str, r: ToolResult, context) -> SummaryTable | None:
    """
    A long result (one row per category and period) turned into the comparison layout people expect:
      status     win  n                 Order status   Before 1 Nov   From 1 Nov   Change   % change
      cancelled  A    9        ->        Cancelled      9              3            -6       -66.7%
      cancelled  B    3                  ...
    Applies when a result has two text columns, one of them with exactly two values (the periods),
    and one number.
    """
    if not r.rows or len(r.columns) != 3:
        return None
    nums = [c for c in r.columns if all(is_number(row.get(c)) or row.get(c) is None for row in r.rows)]
    texts = [c for c in r.columns if c not in nums]
    if len(nums) != 1 or len(texts) != 2:
        return None
    two = [c for c in texts if len({str(row.get(c)) for row in r.rows}) == 2]
    if not two:
        return None
    period = next((c for c in two if any(w in c.lower() for w in PERIOD_WORDS)), two[-1])
    category = next(c for c in texts if c != period)
    measure = nums[0]
    a, b = _period_order(list({str(row.get(period)) for row in r.rows}))
    cells: dict[str, dict[str, float]] = {}
    for row in r.rows:
        cells.setdefault(str(row.get(category)), {})[str(row.get(period))] = row.get(measure)
    unit = "count" if not any(w in measure.lower() for w in NOT_ADDITIVE) else ""
    out = []
    ordered = sorted(cells, key=lambda k: -abs((cells[k].get(a) or 0)))
    for key in ordered:
        va, vb = cells[key].get(a), cells[key].get(b)
        change = None if va is None or vb is None else vb - va
        out.append([period_text(key, "month"), format_value(va, unit), format_value(vb, unit), format_change(change, unit),
                    format_change(pct_change(va, vb), "percent")])
    if unit == "count":
        ta = sum(cells[k].get(a) or 0 for k in cells)
        tb = sum(cells[k].get(b) or 0 for k in cells)
        out.append(["Total", format_value(ta, unit), format_value(tb, unit), format_change(tb - ta, unit),
                    format_change(pct_change(ta, tb), "percent")])
    grain = "week" if "week" in period.lower() else "month" if "month" in period.lower() else "date"
    header = [column_header(r, category)] + [period_text(x, grain) for x in (a, b)] \
        + ["Change", "% change"]
    title = r.args.get("title") or f"{column_header(r, measure)} by {words(category)}"
    return SummaryTable(title=title, header=header, rows=out, numeric=[False, True, True, True, True],
                        sources=[cid], note=f"{column_header(r, measure)}.")


ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]00:00(:00)?)?$")


def period_text(value, grain: str = "date") -> str:
    """A date or a month from a query as people write it ('2017-10' -> 'Oct 2017'); any other text as value_text() has it."""
    text = str(value)
    if ISO_DATE.match(text):
        return format_period(text[:10], grain)
    return format_period(text) if MONTH.match(text) else value_text(value)


def one_row_table(cid: str, r: ToolResult, context) -> SummaryTable | None:
    """
    A one-row result turned on its side, one line per number, because a single wide row is hard to read:
      paid_oct_not_nov  failed  refunded  no_invoice        November invoice   Accounts   Share
      202               5       0         197         ->    No invoice         197        98%
                                                            Failed invoice     5          2%
                                                            Total              202        100%
    Share and Total appear only when the parts add up to the total (parts_of_total). Parts that are zero
    are then left out; they stay in the sources.
    """
    if r.tool != "run_sql" or len(r.rows) != 1:
        return None
    row, shown = r.rows[0], formatted_rows(r, context)[0]
    title = r.args.get("title") or "Result"
    lines, values = r.args.get("line_label"), r.args.get("value_label")
    split = parts_of_total(row, r.args.get("total_column") or "")
    if split:
        total, parts = split
        parts = sorted((c for c in parts if row[c]), key=lambda c: -row[c])
        rows = [[column_header(r, c), str(shown[c]), share_text(row[c] / row[total] * 100)] for c in parts]
        rows.append(["Total", str(shown[total]), "100%"])
        return SummaryTable(title=title, header=[lines or "Group", values or "Number", "Share"], rows=rows,
                            numeric=[False, True, True], sources=[cid])
    rows = []
    for c in r.columns[:LIST_ROWS]:
        text = value_text(shown.get(c, ""))
        rows.append([column_header(r, c), format_period(text[:10]) if ISO_DATE.match(text) else text])
    return SummaryTable(title=title, header=[lines or "Measure", values or "Value"], rows=rows,
                        numeric=[False, True], sources=[cid])


def cited_places(finding, cid: str, r: ToolResult) -> list[tuple[str, dict]]:
    """(column, row) of every number a finding takes from this result, so its table can never hide them."""
    values = [ref.value for ref in finding.numbers if ref.evidence == cid and ref.calculation is None] if finding else []
    values += [i.value for ref in finding.numbers if ref.calculation for i in ref.calculation.inputs
               if i.evidence == cid] if finding else []
    found = [places(v, r) for v in values]
    return [(p[0][0], p[0][2]) for p in found if p and p[0][2] is not r.summary]


def shown_columns(r: ToolResult, cited: set[str]) -> list[str]:
    """At most LIST_COLUMNS columns: the names, then what the finding cites, then the rest, in their own order."""
    columns = [c for c in r.columns if c != "small_sample"]
    names = [c for c in columns if any(isinstance(row.get(c), str) for row in r.rows)]
    ranked = names[:2] + [c for c in columns if c in cited] + columns
    keep = list(dict.fromkeys(ranked))[:max(LIST_COLUMNS, len(set(names[:2]) | cited))]
    return [c for c in columns if c in keep]


def shown_rows(r: ToolResult, cited: list[dict]) -> list[dict]:
    """The first LIST_ROWS rows, plus any later row the finding cites."""
    first = r.rows[:LIST_ROWS]
    return first + [row for row in r.rows[LIST_ROWS:] if any(row is c for c in cited)]


def list_table(cid: str, r: ToolResult, context, finding=None) -> SummaryTable:
    """Any other result: its first rows with numbers formatted (trend, top_n, run_sql, ...)."""
    if r.tool == "trend":
        summary = trend_table(cid, r, context)
        if summary:
            return summary
        header, keys = ["Period", humanize(r.args["metric"])], ["period", "value"]
        title = f"{humanize(r.args['metric'])} per {r.args.get('grain', 'period')}"
    elif r.tool == "top_n":
        header, keys = [humanize(r.args["dimension"].split(".")[-1]), humanize(r.args["metric"])], ["segment", "value"]
        if "share_pct" in r.columns:
            header, keys = header + ["Share of total"], keys + ["share_pct"]
        title = (f"{r.args.get('order', 'top').title()} {plural(humanize(r.args['dimension'].split('.')[-1]))} by "
                 f"{words(r.args['metric'])}, {format_period(r.args.get('period', ''))}")
    else:
        better = one_row_table(cid, r, context) or pivot_table(cid, r, context)
        if better:
            return better
        cited = cited_places(finding, cid, r)
        keys = shown_columns(r, {c for c, _ in cited})
        header, title = [column_header(r, k) for k in keys], r.args.get("title") or humanize(r.tool)
    rows_in = r.rows
    if r.tool == "trend":   # A part-covered edge period (a 2-day week) would look like a collapse
        partial = set(r.summary.get("partial_periods_left_out", []))
        rows_in = [row for row in r.rows if row.get("period") not in partial]
    shown = (rows_in[-LIST_ROWS:] if r.tool == "trend" else rows_in[:LIST_ROWS] if r.tool == "top_n" else
             shown_rows(r, [row for _, row in cited]))
    formatted = formatted_rows(r, context, shown)
    if r.tool == "trend":
        for row in formatted:
            row["period"] = format_period(row.get("period", ""), r.args.get("grain", ""))
    if r.tool not in ("trend", "top_n"):   # dates from a query read as people say them: '5–11 Oct 2026'
        for i, k in enumerate(keys):
            grain = "week" if "week" in k.lower() else "month" if "month" in k.lower() else "date"
            if any(ISO_DATE.match(str(row.get(k, ""))) for row in formatted):
                for row in formatted:
                    if ISO_DATE.match(str(row.get(k, ""))):
                        row[k] = format_period(str(row[k])[:10], grain)
                if grain == "week":
                    header[i] = re.sub(r"\s*(start|starting|begin|beginning)$", "", header[i], flags=re.I) or "Week"
    if r.tool not in ("trend", "top_n"):
        for k in keys:
            signed = "change" in k or "effect" in k
            for row, text in zip(formatted, even_decimals([x.get(k) for x in shown],
                                                          [str(row.get(k, "")) for row in formatted], signed)):
                row[k] = text
    rows = [[format_period(str(row[k])) if MONTH.match(str(row.get(k, ""))) else value_text(row.get(k, "")) for k in keys]
            for row in formatted]
    numeric = [any(isinstance(x.get(k), (int, float)) and not isinstance(x.get(k), bool) for x in shown) for k in keys]
    note = f"Showing {len(shown)} of {r.row_count} rows." if r.row_count > len(shown) else ""
    if len(rows_in) < len(r.rows):
        note = (note + " " if note else "") + "Part-covered periods at the edges are left out."
    return SummaryTable(title=title, header=header, rows=rows, numeric=numeric, note=note, sources=[cid],
                        driver=list_driver(r, context))


def list_driver(r: ToolResult, context) -> str:
    """The one line under a trend or a ranking, written by code from the tool's own summary."""
    s = r.summary
    unit = metric_unit(r, context)
    if r.tool == "trend" and s.get("peak_period"):
        g = r.args.get("grain", "")
        week = "the week of " if g == "week" else ""
        text = f"{humanize(r.args['metric'])} {moved(s.get('overall_pct_change'))}"
        if s.get("first_period") and s.get("last_period"):
            text += f" between {format_period(s['first_period'], g)} and {format_period(s['last_period'], g)}"
        text += (f". The biggest move came in {week}{format_period(s['biggest_move_period'], g)} "
                 f"({format_change(s['biggest_move'], unit)}"
                 + (f", {format_change(s['biggest_move_pct'], 'percent')}" if s.get("biggest_move_pct") is not None else "")
                 + ").")
        if str(s["peak_period"]) not in (str(s.get("first_period")), str(s.get("last_period"))):
            text += f" It peaked at {format_value(s['peak_value'], unit)} in {week}{format_period(s['peak_period'], g)}."
        return scope(r) + (lower_first(text) if scope(r) else text)
    if r.tool == "top_n" and s.get("shown_share_pct") is not None and r.rows:
        dim = words(r.args["dimension"].split(".")[-1])
        first = r.rows[0]
        return (f"{first['segment']} is the largest at {format_value(first.get('share_pct'), 'percent')} of "
                f"{words(r.args['metric'])}; the {len(r.rows)} {plural(dim)} shown make up "
                f"{format_value(s['shown_share_pct'], 'percent')}.")
    return ""


def finding_tables(finding, results: dict[str, ToolResult], context=None) -> list[SummaryTable]:
    """
    At most two readable tables for a finding: the period comparison (with the
    count-versus-average driver line) and the biggest segment breakdown. A
    finding that cites neither gets one table of its first cited result.
    """
    learn(context)
    ids = [cid for cid in cited_ids(finding) if cid in results and not results[cid].error
           and (results[cid].rows or results[cid].tool == "find_causes")]   # a cause scan can hold events and no groups
    tables = []
    comparison = comparison_table(ids, results, context)
    if comparison:
        tables.append(comparison)
    breakdown = next((cid for cid in ids if results[cid].tool == "breakdown_by"), None)
    if breakdown:
        r = results[breakdown]
        tables.append(breakdown_table(breakdown, r, context))
        # The two questions everyone asks next, answered every time.
        for side in ("losses", "gains"):
            t = split_table(breakdown, r, context, side)
            if t:
                tables.append(t)
    # A statistical check the finding cites gets its own small table ("Is the change real?").
    from dashboard.stats_tables import OTHER_DATES, cause_tables, stats_table
    for cid in ids:
        if len(tables) >= 4:
            break
        if results[cid].tool == "find_causes":
            tables += cause_tables(cid, results[cid], context, [n.value for n in finding.numbers if n.evidence == cid])
            continue
        extra = stats_table(cid, results[cid], context)
        if extra:
            tables.append(extra)
    if not tables:
        usable = [cid for cid in ids if results[cid].tool != "describe_table" and results[cid].rows]
        if usable:
            tables.append(list_table(usable[0], results[usable[0]], context, finding))
    elif not breakdown:
        # A query Claude wrote for this finding holds its evidence: "of 443 late orders, 398 were on the way" needs more
        # than the two totals. It comes first when the finding's first number is in it.
        own = next((cid for cid in ids if results[cid].tool == "run_sql"), None)
        if own and len(tables) < 4:
            first = finding.numbers and own in finding.numbers[0].sources
            tables.insert(0 if first else len(tables), list_table(own, results[own], context, finding))
    # Say once, under the last table, which date put the rows in these months.
    # The table of events on other dates names its own date in every row.
    monthly = [t for t in tables if t.title != OTHER_DATES]
    dates = {results[cid].summary.get("dated_by") for t in monthly for cid in t.sources if cid in results} - {None}
    if len(dates) == 1 and monthly:
        monthly[-1].note = (monthly[-1].note + " " if monthly[-1].note else "") + f"Months by {date_words(dates.pop())}."
    return tables


def date_words(column: str) -> str:
    """'orders.order_purchase_timestamp' -> 'order purchase date', 'users.created_at' -> 'created date'."""
    name = re.sub(r"_?(timestamp|datetime|date|time|at|on)$", "", column.split(".")[-1].lower())
    return f"{words(name)} date".strip()


def table_html(t: SummaryTable) -> str:
    """
    A real HTML table with the styles written inline, so it pastes cleanly, borders
    and alignment included, into Google Docs, Sheets, Word and PowerPoint.

    Works in light and dark mode: the text colour is inherited from the page
    ("color:inherit"), so it is dark on a light page or document and light in the
    app's dark theme. A fixed near-black would vanish on a dark background. Muted
    text uses opacity instead of a grey, and the lines are a see-through grey, so
    both work on either background.
    """
    line = "rgba(128,128,128,0.35)"
    cell = f"padding:6px 12px;border-bottom:1px solid {line};font-size:14px;color:inherit;"
    head = "".join(
        f"<th style='{cell}text-align:{'right' if num else 'left'};opacity:0.75;font-weight:600;"
        f"border-bottom:1px solid rgba(128,128,128,0.6)'>{escape(h)}</th>" for h, num in zip(t.header, t.numeric))
    body = "".join(
        "<tr>" + "".join(
            f"<td style='{cell}text-align:{'right' if num else 'left'};"
            f"{'font-variant-numeric:tabular-nums;' if num else ''}"
            f"{'font-weight:600;' if row and row[0] == 'Total' else ''}"
            f"{'color:#A8500A;' if num and v.startswith('-') else ''}'>{escape(v)}</td>"
            for v, num in zip(row, t.numeric)) + "</tr>"
        for row in t.rows)
    lines = "".join(f"<p style='margin:6px 0 0;font-size:14px;color:inherit'><em>{escape(x)}</em></p>"
                    for x in [t.driver] if x)
    note = (f"<p style='margin:4px 0 0;font-size:12px;color:inherit;opacity:0.7'>{escape(t.note)}</p>"
            if t.note else "")
    return (f"<div class='summary-table' style='margin:8px 0 12px;color:inherit;font-family:Inter,Segoe UI,Helvetica,Arial,sans-serif'>"
            f"<table style='border-collapse:collapse;font-family:Inter,Segoe UI,Helvetica,Arial,sans-serif;"
            f"color:inherit;background:transparent'><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
            f"{lines}{note}</div>")


def small_title(t: SummaryTable) -> str:
    return (f"<p style='margin:4px 0;font-size:13px;font-weight:600;color:inherit;opacity:0.85'>{escape(t.title)}</p>"
            if t.title else "")


def tables_html(tables: list[SummaryTable]) -> str:
    """
    A finding's tables as HTML, with the "Where the losses came from" and
    "Where the gains came from" tables side by side. Every table sits under its own small title.
    """
    out, i = [], 0
    while i < len(tables):
        t = tables[i]
        if t.kind:
            group = [t]
            while i + 1 < len(tables) and tables[i + 1].kind and len(group) < 2:
                i += 1
                group.append(tables[i])
            cells = "".join(
                f"<div style='flex:1 1 260px;min-width:240px'>{small_title(g)}{table_html(g)}</div>" for g in group)
            out.append(f"<div style='display:flex;flex-wrap:wrap;gap:24px'>{cells}</div>")
        else:
            out.append(small_title(t) + table_html(t))
        i += 1
    return "".join(out)
