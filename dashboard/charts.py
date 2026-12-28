"""
dashboard/charts.py: turn a ChartSpec into a Plotly chart. No AI here.

A ChartSpec (schemas/report.py) says "draw a bar chart of tool result t3,
segment on the x axis, change on the y axis". This file:

  check_spec()      checks the spec against the real result: does t3 exist and
                    did it succeed, is it cited by the finding, are x and y real
                    columns, are the y values numbers?
  default_spec()    a sensible chart for a tool result, chosen by code. Used when
                    Claude's pick fails the check, and as the choices you can
                    switch between at checkpoint 4.
  chart_rows()      the rows the chart will draw (at most MAX_BARS for bar charts)
  bridge()          the bars of a bridge (waterfall): start total, each
                    driver, "Other", end total. Shared with the PowerPoint export.
  build_figure()    the Plotly figure, drawn from those rows only

Because every chart is drawn from a tool result, a chart can never show a
number that didn't come out of a query. Analogy: Claude picks the chart type
in Excel's "Insert chart" menu and selects the columns; it can't type into the cells.

One look, the same in the app, the report and the deck (reports/slides.py):
  - a muted corporate palette: navy for totals and the current period, slate grey
    for context, and ONE highlight colour for the thing that matters (the biggest
    driver of a change), so the eye goes straight to it
  - charts sized to their content: a two-bar comparison is a small chart with slim
    bars, a twelve-bar breakdown a wide one (figure_size)
  - months written as people write them ("Oct 2026", not "2026-10")
  - the trend line marks its turning point; bridges start at the old total and end
    at the new one

Hovering any bar or point shows its value, written the same way as everywhere
else (97.4M, -6.3%, -9.9 pts). The app draws these with theme=None, so
Streamlit doesn't repaint them, and PLOTLY_CONFIG makes the camera icon
download a sharp PNG named after the chart.
"""

import re

import plotly.graph_objects as go

from core.formatting import even_decimals, format_change, format_period, format_value
from core.headers import column_header, is_fraction
from core.naming import filter_words, label, value_text, words
from schemas.context import DatasetContext
from schemas.report import ChartSpec
from tools.base import ToolResult

MAX_BARS = 12  # more than this and a bar chart stops being readable
MIN_EXPLAINED_PCT = 5   # a group that explains less of a change than this is left out of charts and tables


def stands_out(row: dict) -> bool:
    """A group worth showing: it explains something, and more than its size alone would."""
    return row["explained_pct"] >= MIN_EXPLAINED_PCT and (row.get("beyond_size_pct") or 0) > 0


def plotly_config(title: str = "chart", responsive: bool = True) -> dict:
    """
    Settings for the chart toolbar. The camera icon downloads the chart as a PNG at
    twice screen resolution, named after its title, so it stays sharp on a slide.
    """
    name = "".join(ch if ch.isalnum() else "_" for ch in title.lower()).strip("_")[:60] or "chart"
    return {"displaylogo": False, "responsive": responsive, "displayModeBar": True,
            # only the camera: zoom buttons add nothing here and would cover the title of a narrow chart
            "modeBarButtonsToRemove": ["select2d", "lasso2d", "autoScale2d", "zoom2d", "pan2d", "zoomIn2d",
                                       "zoomOut2d", "resetScale2d"],
            "toImageButtonOptions": {"format": "png", "filename": name, "scale": 2}}

# The palette (also used by reports/slides.py). One highlight colour only.
NAVY, SLATE, LIGHT, ACCENT = "#14213D", "#9AA1AC", "#C9CDD3", "#F08A24"
ACCENT_TEXT = "#A8500A"   # orange dark enough to read as small text
TEXT, MUTED, GRID = "#3A4558", "#6A7179", "#E2E0D8"
FONT = "Inter, Segoe UI, Helvetica, Arial, sans-serif"
BRIDGE_DRIVERS = 5   # a bridge shows the 5 biggest movers and folds the rest into "Other"


# ---------------------------------------------------------------------------
# Which chart fits which tool result
# ---------------------------------------------------------------------------

def default_spec(finding: int, call_id: str, result: ToolResult, question_type: str = "driver") -> ChartSpec | None:
    """
    The chart code would pick for this kind of result, or None if it has nothing to draw.
    The kind of question decides how a breakdown is shown: a bridge for
    "why did it change", a ranking of the latest values for a comparison.
    """
    if result.error or not result.rows:
        return None
    m = humanize_name(result.args.get("metric", ""))
    moved = "effect_on_total" if "effect_on_total" in result.columns else "change"
    dim = words(str(result.args.get("dimension", "")).split(".")[-1])
    a, b = format_period(result.args.get("period_a", "")), format_period(result.args.get("period_b", ""))
    breakdown = (("bar", "segment", ["value_b"], f"{m} by {dim}, {b}") if question_type in ("comparison", "snapshot")
                 else ("waterfall", "segment", [moved], f"What moved {words(result.args.get('metric', ''))} from {a} to {b}"))
    choices = {
        "compare_periods": ("bar", "period", ["value"], f"{m}: {a} vs {b}"),
        "breakdown_by": breakdown,
        "decompose_metric": ("waterfall", "component", ["effect_on_total"],
                             f"{humanize_name(result.args.get('total_metric', ''))}: volume vs value, {a} to {b}"),
        "trend": ("line", "period", ["value"], f"{m} per {result.args.get('grain')}"),
        "distribution": ("bar", "from", ["row_count"], f"Spread of {result.args.get('column')}"),
        "top_n": ("bar", "segment", ["value"], f"{result.args.get('order', 'top').title()} {dim} by {words(result.args.get('metric', ''))}"),
        # The statistical lens. Tests and splits read best as their own small table (see
        # dashboard/stats_tables.py); results with a shape get a chart.
        "expected_range": ("line", "period", ["value"], f"{m} compared with earlier periods"),
        "unusual_points": ("line", "period", ["value"], f"{m} per {result.args.get('grain')}, unusual points marked"),
        "find_causes": ("bar", "group", ["explained_pct"], f"How much of the change in {words(result.args.get('metric', ''))} each group explains"),
        "mix_vs_rate": ("bar", "segment", ["total_effect"], f"Effect of each {dim} on {words(result.args.get('metric', ''))}, {a} to {b}"),
        "pareto": ("bar", "segment", ["value"], f"{m} by {dim}, biggest first"),
        "check_groups": ("bar", "segment", ["rate_pct" if "rate_pct" in result.columns else "average"],
                         f"{label(result.args.get('measure', ''))} by group"),
        "active_users": ("line", "period", ["active"], f"Active per {result.args.get('grain', 'period')}"),
        "funnel": ("bar", "step", ["entities"], "Funnel: how many reach each step"),
    }
    chart_type, x, y, title = choices.get(result.tool, ("table", result.columns[0], [], result.args.get("title") or f"Result of {call_id}"))
    if not all(c in result.columns for c in [x, *y]):
        chart_type, x, y = "table", result.columns[0], []
    if chart_type == "waterfall" and not adds_up(result, y[0]):
        chart_type, y, title = "bar", ["value_a", "value_b"], f"{m} by {dim}, {a} and {b}"
    title = title_with_filter(title, result)
    return ChartSpec(finding=finding, chart_type=chart_type, source=call_id, x=x, y=y, title=title)


def adds_up(result: ToolResult, column: str) -> bool:
    """
    True if this column's values are parts of one change, so a bridge may stack them. A state's own fall in an
    average score is not: stacking 27 of those "adds up" to a fall of 8 on a scale of 5.
    """
    if result.tool == "breakdown_by":
        return column == "effect_on_total" or (column == "change" and result.summary.get("total_a") is not None)
    return (result.tool, column) in {("decompose_metric", "effect_on_total"), ("mix_vs_rate", "total_effect")}


def title_with_filter(title: str, result: ToolResult) -> str:
    """'Order count per day' about late orders only -> 'Order count per day (delivery result: Late)'."""
    values = [str(v) for f in (result.args.get("filters") or {}).values() for v in (f if isinstance(f, (list, tuple)) else [f])]
    # Case counts: "late November" does not say that the chart shows only orders that were "Late".
    about = {w[:5].lower() for c in result.args.get("filters") or {} for w in words(str(c).split(".")[-1]).split()} | {
        w[:5].lower() for w in words(str(result.args.get("metric", ""))).split()}
    named = lambda v: any(w[:5].lower() in about for w in re.findall(rf"\b{re.escape(v)}\s+(\w+)", title, re.IGNORECASE))
    if values and all(named(value_text(v)) for v in values):
        return title   # "late orders" says it already, whatever the case
    if not values or all(re.search(rf"\b{re.escape(w)}\b", title) for w in map(value_text, values)):
        return title
    return f"{title} ({filter_words(result.summary.get('filter') or ', '.join(values))})"


def humanize_name(name: str) -> str:
    """avg_order_value -> Avg order value, mrr -> MRR (see core/naming.py)."""
    return label(name)


def is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def check_spec(spec: ChartSpec, results: dict[str, ToolResult], cited: set[str] | None = None) -> str:
    """'' if the chart can be drawn as specified, otherwise the problem in one sentence."""
    result = results.get(spec.source)
    if result is None:
        return f"There is no tool result '{spec.source}'."
    if cited is not None and spec.source not in cited:
        return f"Finding {spec.finding} does not cite {spec.source}, so a chart of it would not support the finding."
    if result.error or not result.rows:
        return f"Tool result {spec.source} has no rows to draw."
    if spec.chart_type == "table":
        return ""
    missing = [c for c in [spec.x, *spec.y] if c not in result.columns]
    if missing:
        return f"{spec.source} has no column(s) {', '.join(missing)}. Its columns: {', '.join(result.columns)}."
    if not 1 <= len(spec.y) <= 2:
        return "A chart needs one or two y columns."
    if spec.chart_type in ("waterfall", "line") and len(spec.y) != 1:
        return f"A {spec.chart_type} chart takes exactly one y column."
    if spec.chart_type == "waterfall" and not adds_up(result, spec.y[0]):
        return f"The values of '{spec.y[0]}' in {spec.source} don't add up to one change, so a bridge would mislead."
    for col in spec.y:
        if not any(is_number(r.get(col)) for r in result.rows):
            return f"Column '{col}' of {spec.source} has no numbers to draw."
    return ""


def chart_rows(spec: ChartSpec, result: ToolResult) -> list[dict]:
    """The rows the chart draws. Bar charts keep the first MAX_BARS (tools already sort the biggest first)."""
    rows = result.rows
    if spec.chart_type == "bar" and len(spec.y) == 1 and spec.x == "segment" and not is_change(spec.y[0]):
        # a ranking reads best biggest first
        rows = sorted(rows, key=lambda r: r.get(spec.y[0]) if is_number(r.get(spec.y[0])) else float("-inf"),
                      reverse=True)
    if spec.chart_type == "bar" and result.tool == "find_causes" and spec.y == ["explained_pct"]:
        # only the groups that explain something, strongest first: the same ones the table shows
        ranked = sorted(rows, key=lambda r: r["explained_pct"], reverse=True)
        rows = [r for r in ranked if stands_out(r)] or ranked[:1]
    if spec.chart_type in ("bar", "line") and result.tool == "run_sql" and is_time(rows, spec.x):
        rows = sorted(rows, key=lambda r: str(r[spec.x]))   # months read from left to right, whatever order the query gave
        rows = rows[-MAX_BARS:] if spec.chart_type == "bar" else rows
    if spec.chart_type in ("bar", "waterfall"):
        rows = rows[:MAX_BARS]
    if spec.chart_type == "line":   # a part-covered first or last period would draw a fake collapse
        partial = set(result.summary.get("partial_periods_left_out", []))
        rows = [r for r in rows if r.get(spec.x) not in partial]
    return rows


MONTH = re.compile(r"^\d{4}-\d{2}$")


DAY = re.compile(r"^\d{4}-\d{2}-\d{2}")


def is_time(rows: list[dict], x: str) -> bool:
    """True when the bars stand for months or days."""
    return bool(rows) and all(MONTH.match(str(r.get(x))) or DAY.match(str(r.get(x))) for r in rows)


def highlighted(spec: ChartSpec, result: ToolResult, rows: list[dict]) -> int | None:
    """
    Which bar of a single series stands out: the biggest mover of changes, the later of two periods, and otherwise
    the leader. A ranking from a tool has its leader first; a query of Claude's comes in any order, so there it is
    the highest bar.
    """
    values = [r.get(spec.y[0]) for r in rows]
    sizes = [abs(v) if is_number(v) else -1 for v in values]
    if not rows:
        return None
    if is_change(spec.y[0]):
        return sizes.index(max(sizes))
    if len(rows) == 2 and (spec.x == "period" or is_time(rows, spec.x)):
        return 1
    return sizes.index(max(sizes)) if result.tool == "run_sql" else 0


def bar_label(row: dict, x: str, grain: str = "") -> str:
    """What stands under a bar: 'Oct 2026', 'Pune', or '24 Nov 2017 + 2 days' for a group of unusual days."""
    if x == "period":
        return format_period(row.get(x), grain)
    if MONTH.match(str(row.get(x))):
        return format_period(str(row.get(x)))
    if x == "group" and row.get("factor") == "unusual_days":
        days = [d.strip() for d in str(row["group"]).split(",")]
        more = len(days) - 1
        return format_period(days[0], "date") + (f" + {more} day{'s' if more > 1 else ''}" if more else "")
    return str(row.get(x))


def small_decimals(values: list, unit: str) -> int | None:
    """
    Decimals for plain numbers so small that the usual two would blur them together (-0.071 and -0.068 both
    read -0.07), or None when the usual format is fine.
    """
    biggest = max((abs(v) for v in values if is_number(v)), default=0)
    return 3 if not unit_is_percent(unit) and 0 < biggest < 0.1 else None


def unit_is_percent(unit: str) -> bool:
    return unit in ("percent", "%", "pct", "pts", "points", "share", "fraction")


def is_change(column: str) -> bool:
    return any(w in column for w in ("change", "effect", "contribution"))


def unit_for(spec: ChartSpec, result: ToolResult, context: DatasetContext | None = None) -> str:
    """The unit for a chart's value labels: % for pct columns, count for row counts, otherwise the metric's unit."""
    if any(c.endswith("_pts") for c in spec.y):
        return "pts"
    if any("pct" in c for c in spec.y):
        return "percent"
    if spec.y and all(is_fraction(result, c) for c in spec.y):
        return "fraction"
    if any(c in ("row_count", "rows_a", "rows_b") for c in spec.y):
        return "count"
    metric = context.metric(result.args.get("metric") or result.args.get("total_metric") or "") if context else None
    return metric.unit if metric else ""


# ---------------------------------------------------------------------------
# Bridges (waterfalls)
# ---------------------------------------------------------------------------

def bridge(spec: ChartSpec, result: ToolResult) -> list[dict]:
    """
    The bars of a bridge, in order: [{label, value, kind, base, top}] where kind is
    "total" (start and end) or "step", and base/top are where the bar floats.

      decompose_metric:  Oct total -> volume effect -> value effect -> Nov total
      breakdown_by:      Oct total -> 5 biggest movers -> Other -> Nov total
                         (an average uses each segment's effect on the overall value)

    The biggest step is flagged key=True: it gets the highlight colour.
    """
    rows = result.rows
    col = spec.y[0]
    s = result.summary
    start, end = next(((s.get(a), s.get(b)) for a, b in (("total_a", "total_b"), ("overall_a", "overall_b"),
                                                         ("value_a", "value_b")) if is_number(s.get(a))), (None, None))
    steps = [(str(r.get(spec.x)), r.get(col) or 0) for r in rows]
    if result.tool == "decompose_metric":
        count, total = result.args.get("count_metric", ""), result.args.get("total_metric", "")
        noun = words(count.replace("_count", "").replace("count_", "")) or "row"
        names = [f"Volume<br>(number of {noun}s)", f"Value<br>({words(total)} per {noun})"]
        steps = [(names[i] if i < 2 else label, v) for i, (label, v) in enumerate(steps)]
    elif len(steps) > BRIDGE_DRIVERS + 1:
        shown = steps[:BRIDGE_DRIVERS]
        left = max(result.row_count, len(steps)) - BRIDGE_DRIVERS
        # From the totals, not from the rows: a long result keeps only its first rows.
        rest = (end - start - sum(v for _, v in shown) if is_number(start) and is_number(end)
                else sum(v for _, v in steps[BRIDGE_DRIVERS:]))
        steps = [*shown, (f"Other ({left})", rest)]
    bars = []
    if is_number(start) and is_number(end):
        level = start
        bars.append({"label": format_period(result.args.get("period_a", "")) or "Before", "value": start,
                     "kind": "total", "base": 0, "top": start})
        for label, v in steps:
            bars.append({"label": label, "value": v, "kind": "step", "base": min(level, level + v),
                         "top": max(level, level + v)})
            level += v
        bars.append({"label": format_period(result.args.get("period_b", "")) or "After", "value": end,
                     "kind": "total", "base": 0, "top": end})
    else:
        level = 0.0
        for label, v in steps:
            bars.append({"label": label, "value": v, "kind": "step", "base": min(level, level + v),
                         "top": max(level, level + v)})
            level += v
        bars.append({"label": "Net change", "value": level, "kind": "total", "base": min(0, level), "top": max(0, level)})
    step_bars = [b for b in bars if b["kind"] == "step" and not b["label"].startswith("Other")]
    key = max(step_bars, key=lambda b: abs(b["value"]), default=None)
    for b in bars:
        b["key"] = b is key
    return bars


def bridge_texts(bars: list[dict], unit: str) -> list[str]:
    """The value over each bar. Steps far smaller than the totals (-0.071 of 4.11) get an extra decimal."""
    places = small_decimals([b["value"] for b in bars if b["kind"] == "step"], unit)
    values = [b["value"] for b in bars if b["kind"] == "total"]
    totals = iter(even_decimals(values, [format_value(v, unit) for v in values]))
    return [next(totals) if b["kind"] == "total" else
            f"{b['value']:+.{places}f}" if places else format_change(b["value"], unit) for b in bars]


def bridge_range(bars: list[dict]) -> tuple[float, float] | None:
    """
    A y-axis range that zooms in on the steps when the totals dwarf them (an 87M
    total with 1M steps would otherwise show flat steps). None means start at zero.
    """
    totals = [b for b in bars if b["kind"] == "total"]
    if not totals or any(b["top"] <= 0 for b in totals):
        return None
    lo = min(b["base"] for b in bars if b["kind"] == "step") if any(b["kind"] == "step" for b in bars) else 0
    lo = min(lo, min(b["top"] for b in totals))
    hi = max(b["top"] for b in bars)
    if lo < 0.5 * hi:
        return None
    pad = 0.35 * (hi - lo) or 0.05 * hi
    return max(0, lo - pad), hi + 0.25 * pad


def figure_size(spec: ChartSpec, n: int) -> tuple[int | None, int]:
    """
    (width in px, height in px). Bars get a width that grows with their number, so
    two bars make a small chart with slim bars and twelve bars a wide one. Lines
    use the full width (None).
    """
    if spec.chart_type == "line":
        return None, 340
    width = int(min(900, max(520 if spec.chart_type == "waterfall" else 380, 170 + 72 * n)))
    return width, 320 if n <= 3 else 360


def bar_gap(n: int) -> float:
    """Space between bars as a share of each slot: more space when there are few bars, so they stay slim."""
    return 0.6 if n <= 2 else 0.5 if n <= 4 else 0.35


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------

def series_name(column: str, result: ToolResult) -> str:
    """value_a, rate_a, share_a_pct -> the period it stands for (Oct 2026), so the legend says what each colour is."""
    side = re.search(r"_([ab])(_pct)?$", column)
    period = result.args.get(f"period_{side[1]}") if side else None
    if not period:
        return column_header(result, column)
    what = column[:side.start()]
    return format_period(period) if what in ("value", "rate") else f"{label(what)}, {format_period(period)}"


def series_names(spec: ChartSpec, result: ToolResult) -> list[str]:
    """The legend: only the periods when both series show the same thing (share_a and share_b)."""
    sides = [re.search(r"_([ab])(_pct)?$", c) for c in spec.y]
    if len(sides) == 2 and all(sides) and len({c[:s.start()] for c, s in zip(spec.y, sides)}) == 1:
        periods = [result.args.get(f"period_{s[1]}") for s in sides]
        if all(periods):
            return [format_period(p) for p in periods]
    return [series_name(c, result) for c in spec.y]


def style(fig: go.Figure, spec: ChartSpec, unit: str, legend: bool, n: int = 0) -> go.Figure:
    width, height = figure_size(spec, n)
    fig.update_layout(
        title={"text": spec.title, "font": {"size": 15, "color": TEXT}, "x": 0, "xanchor": "left"},
        template="plotly_white", height=height, width=width, autosize=width is None,
        margin={"l": 10, "r": 10, "t": 56, "b": 10},
        font={"family": FONT, "size": 12, "color": MUTED},
        showlegend=legend, legend={"orientation": "h", "y": 1.02, "x": 1, "xanchor": "right", "yanchor": "bottom"},
        barcornerradius=3, bargap=bar_gap(n), bargroupgap=0.1,
        # Hover box: white with dark text, set explicitly. Without a text colour, a dark app theme
        # makes the text white too, and the box looks blank.
        hoverlabel={"bgcolor": "white", "bordercolor": GRID, "font": {"color": TEXT, "size": 12}},
        paper_bgcolor="white", plot_bgcolor="white", uniformtext={"minsize": 9, "mode": "hide"},
    )
    fig.update_xaxes(showgrid=False, linecolor=GRID, type="category", tickfont={"color": MUTED})
    fig.update_yaxes(gridcolor=GRID, zerolinecolor="#BDC5CE", showticklabels=spec.chart_type == "line",
                     ticksuffix="%" if unit == "percent" else "", tickformat=".0%" if unit == "fraction" else None)
    return fig


def build_figure(spec: ChartSpec, result: ToolResult, unit: str = "") -> go.Figure | None:
    """
    The Plotly figure for a checked spec, or None for a table (the app shows the
    rows instead). unit is the metric's unit, used for the value labels.
    """
    if spec.chart_type == "table":
        return None
    rows = chart_rows(spec, result)
    grain = result.args.get("grain", "")
    x = [bar_label(r, spec.x, grain) for r in rows]
    dates = spec.chart_type == "line" and spec.x == "period" and grain in ("day", "week")
    label = lambda v: format_value(v, unit) if is_number(v) else ""
    change_label = lambda v: format_change(v, unit) if is_number(v) else ""

    if spec.chart_type == "line":
        y = [r.get(spec.y[0]) for r in rows]
        names = x
        if dates:   # many days or weeks: a real date axis, so Plotly spaces the labels out
            x = [str(r.get(spec.x)) for r in rows]
        fig = go.Figure(go.Scatter(x=x, y=y, mode="lines+markers", line={"color": NAVY, "width": 2},
                                   marker={"size": 6 if len(y) > 12 else 7, "color": NAVY}, name=spec.y[0],
                                   customdata=[[n, label(v)] for n, v in zip(names, y)],
                                   hovertemplate="%{customdata[0]}<br>%{customdata[1]}<extra></extra>"))
        # the turning point, worked out by the trend tool: the biggest move, in the highlight colour
        turn = result.summary.get("biggest_move_period")
        if turn is not None and spec.y[0] == "value":
            i = next((k for k, r in enumerate(rows) if r.get("period") == turn), None)
            if i is not None:
                fig.add_trace(go.Scatter(x=[x[i]], y=[y[i]], mode="markers", marker={"size": 11, "color": ACCENT},
                                         hoverinfo="skip", showlegend=False))
                fig.add_annotation(x=x[i], y=y[i], text=f"Biggest move: {change_label(result.summary.get('biggest_move'))}",
                                   showarrow=True, arrowhead=0, arrowcolor=ACCENT, ay=-36, ax=-30,
                                   font={"color": ACCENT_TEXT, "size": 12})
        fig = style(fig, spec, unit, legend=False, n=len(rows))
        if dates:
            fig.update_xaxes(type="date", tickformat="%d %b %Y" if grain == "day" else "%d %b", nticks=10)
        return fig

    if spec.chart_type == "waterfall":
        bars = bridge(spec, result)
        colours = [NAVY if b["kind"] == "total" else ACCENT if b["key"] else SLATE for b in bars]
        texts = bridge_texts(bars, unit)
        fig = go.Figure(go.Bar(
            x=[b["label"] for b in bars], y=[b["top"] - b["base"] for b in bars], base=[b["base"] for b in bars],
            marker_color=colours, text=texts, textposition="outside", cliponaxis=False,
            textfont={"color": TEXT}, customdata=texts, hovertemplate="%{x}<br>%{customdata}<extra></extra>",
        ))
        # thin connector lines from the top of each bar to the start of the next
        level = None
        for i, b in enumerate(bars):
            end_level = b["top"] if b["kind"] == "total" else (b["top"] if b["value"] >= 0 else b["base"])
            if level is not None:
                fig.add_shape(type="line", x0=i - 1 + 0.33, x1=i - 0.33, y0=level, y1=level,
                              xref="x", yref="y", line={"color": "#BDC5CE", "width": 1, "dash": "dot"})
            level = end_level
        zoom = bridge_range(bars)
        if zoom:
            fig.update_yaxes(range=list(zoom))
            fig.add_annotation(text="Axis does not start at zero", xref="paper", yref="paper", x=1, y=1.0,
                               xanchor="right", yanchor="bottom", showarrow=False, font={"size": 10, "color": MUTED})
        fig = style(fig, spec, unit, legend=False, n=len(bars))
        fig.update_layout(bargap=0.35)
        return fig

    # bar: one series gets value labels; two series side by side get a legend instead
    fig = go.Figure()
    two, names = len(spec.y) > 1, series_names(spec, result)
    for i, col in enumerate(spec.y):
        y = [r.get(col) for r in rows]
        if two:                                   # before vs after: grey then navy
            colour = SLATE if i == 0 else NAVY
        else:                                     # one bar stands out, the rest are grey
            key = highlighted(spec, result, rows)
            colour = [(ACCENT if is_change(col) else NAVY) if k == key else SLATE for k in range(len(y))]
        places = small_decimals(y, unit)
        texts = [(f"{v:{'+' if is_change(col) else ''}.{places}f}" if is_number(v) else "") if places
                 else change_label(v) if is_change(col) else label(v) for v in y]
        fig.add_bar(x=x, y=y, name=names[i], marker_color=colour,
                    text=None if two else texts, textposition="outside", cliponaxis=False,
                    textfont={"color": TEXT}, customdata=texts,
                    hovertemplate=f"{names[i]}<br>%{{x}}: %{{customdata}}<extra></extra>")
    fig = style(fig, spec, unit, legend=two, n=len(rows) * (2 if two else 1) if two else len(rows))
    if two:
        fig.update_yaxes(showticklabels=True)
    return fig
