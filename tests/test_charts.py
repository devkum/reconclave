"""
Tests for the charts, the KPI cards and number formatting. No AI involved.

The tiny database (tests/conftest.py) has known answers: revenue 1000 in
October and 1500 in November; Pune -200, Delhi +700.
"""

from types import SimpleNamespace

import pytest
import plotly.graph_objects as go

from core.formatting import compact, format_change, format_value, unit_from_label
from dashboard.charts import (MAX_BARS, NAVY, SLATE, bridge, build_figure, chart_rows, check_spec, default_spec, plotly_config,
                              series_names, title_with_filter, unit_for)
from dashboard.tables import formatted_rows
from dashboard.export import part_months
from dashboard.kpis import KPI, kpi_cards, latest_complete_months, without_empty_edges
from orchestrator import asked_part
from schemas.report import ChartSpec
from tools.base import ToolResult
from tools.registry import run_tool

OCT_NOV = {"period_a": "2026-10", "period_b": "2026-11"}


def results_for(tiny_db, tiny_context):
    calls = {
        "t1": ("compare_periods", {"metric": "revenue", **OCT_NOV}),
        "t2": ("breakdown_by", {"metric": "revenue", "dimension": "city", **OCT_NOV}),
        "t3": ("decompose_metric", {"total_metric": "revenue", "count_metric": "order_count", **OCT_NOV}),
        "t4": ("trend", {"metric": "revenue", "start": "2026-10", "end": "2026-11", "grain": "month"}),
        "t5": ("run_sql", {"sql": "SELECT city, COUNT(*) AS orders FROM orders GROUP BY city", "title": "Orders by city"}),
    }
    return {cid: run_tool(name, args, tiny_context, tiny_db) for cid, (name, args) in calls.items()}


def test_formatting():
    assert format_value(97412345.5, "currency") == "97.4M"
    assert format_value(-2_150_000, "currency") == "-2.15M"
    assert format_value(45_300, "count") == "45.3K"
    assert format_value(1234, "count") == "1,234"
    assert format_value(-6.27, "percent") == "-6.3%"      # one decimal for percentages
    assert format_change(568, "count") == "+568" and format_change(-5_870_000, "currency") == "-5.87M"
    assert format_value(250.0, "currency") == "250"
    assert format_value(None) == "n/a"
    assert compact(1_250_000_000) == "1.25B"
    assert unit_from_label("Revenue change, Nov vs Oct (%)") == "percent"
    assert unit_from_label("Pune revenue (currency)") == ""


def test_default_charts_fit_each_tool(tiny_db, tiny_context):
    results = results_for(tiny_db, tiny_context)
    kinds = {cid: default_spec(1, cid, r).chart_type for cid, r in results.items()}
    assert kinds == {"t1": "bar", "t2": "waterfall", "t3": "waterfall", "t4": "line", "t5": "table"}
    # The kind of question decides how a breakdown is shown
    assert default_spec(1, "t2", results["t2"], "comparison").chart_type == "bar"
    for cid, r in results.items():
        spec = default_spec(1, cid, r)
        assert check_spec(spec, results) == ""          # code's own picks always pass the check
    assert default_spec(1, "t9", ToolResult(tool="trend", args={}, error="boom")) is None


def test_figures_draw_the_real_numbers(tiny_db, tiny_context):
    results = results_for(tiny_db, tiny_context)
    grouped = ChartSpec(finding=1, chart_type="bar", source="t2", x="segment", y=["value_a", "value_b"], title="x")
    bars = build_figure(grouped, results["t2"], "currency")
    assert isinstance(bars, go.Figure)
    assert [t.name for t in bars.data] == ["Oct 2026", "Nov 2026"]     # the legend names the periods, as people write them
    delhi = list(bars.data[0].x).index("Delhi")
    assert bars.data[0].y[delhi] == 700 and bars.data[1].y[delhi] == 1400

    waterfall = build_figure(default_spec(1, "t3", results["t3"]), results["t3"], "currency")
    w = waterfall.data[0]
    tops = [b + h for b, h in zip(w.base, w.y)]
    assert tops[0] == 1000 and tops[-1] == 1500                        # start and end totals from the tool
    assert list(w.text) == ["1,000", "+250", "+250", "1,500"]          # the two effects add up to the change

    bridge_fig = build_figure(default_spec(1, "t2", results["t2"]), results["t2"], "currency")
    assert list(bridge_fig.data[0].x) == ["Oct 2026", "Delhi", "Pune", "Nov 2026"]   # old total -> movers -> new total
    assert bridge_fig.data[0].marker.color[1] == "#F08A24"             # the biggest mover gets the highlight

    line = build_figure(default_spec(1, "t4", results["t4"]), results["t4"])
    assert list(line.data[0].y) == [1000, 1500]
    assert build_figure(default_spec(1, "t5", results["t5"]), results["t5"]) is None  # tables aren't drawn


def test_check_spec_catches_bad_picks(tiny_db, tiny_context):
    results = results_for(tiny_db, tiny_context)
    spec = lambda **kw: ChartSpec(**{"finding": 1, "chart_type": "bar", "source": "t2", "x": "segment",
                                     "y": ["change"], "title": "x", **kw})
    assert check_spec(spec(), results) == ""
    assert "no tool result" in check_spec(spec(source="t42"), results)
    assert "does not cite" in check_spec(spec(), results, cited={"t1"})
    assert "no column" in check_spec(spec(y=["profit"]), results)
    assert "no numbers" in check_spec(spec(y=["segment"]), results)       # text can't go on a y axis
    assert "exactly one" in check_spec(spec(chart_type="line", y=["value_a", "value_b"]), results)


def test_bar_charts_keep_the_biggest_rows():
    rows = [{"segment": f"s{i}", "change": -i} for i in range(30)]
    result = ToolResult(tool="breakdown_by", args={}, columns=["segment", "change"], rows=rows, row_count=30)
    spec = ChartSpec(finding=1, chart_type="bar", source="t1", x="segment", y=["change"], title="x")
    assert len(chart_rows(spec, result)) == MAX_BARS


def test_kpi_cards(tiny_db, tiny_context):
    cards = kpi_cards(tiny_context, tiny_db, periods=("2026-10", "2026-11"))
    assert [c.metric for c in cards] == ["revenue", "order_count", "avg_order_value"]  # totals first
    revenue = cards[0]
    assert (revenue.value_a, revenue.value_b, revenue.pct_change) == (1000, 1500, 50.0)
    assert revenue.sql  # every KPI carries the SQL that produced it


def test_the_metric_you_asked_about_leads_the_kpi_cards(tiny_db, tiny_context):
    cards = kpi_cards(tiny_context, tiny_db, periods=("2026-10", "2026-11"), first="avg_order_value")
    assert [c.metric for c in cards] == ["avg_order_value", "revenue", "order_count"]


def test_a_question_about_a_part_leads_with_that_part_and_its_share(tiny_db, tiny_context):
    calls = {f"t{n}": run_tool("compare_periods", {"metric": "revenue", **OCT_NOV, **more}, tiny_context, tiny_db)
             for n, more in enumerate(({"filters": {"city": "Pune"}}, {"filters": {"city": "Pune"}}, {}))}
    run = SimpleNamespace(results_by_id=calls, plan=SimpleNamespace(metric="revenue"))
    only = asked_part(run)
    assert only == {"city": "Pune"}
    part, share, *rest = kpi_cards(tiny_context, tiny_db, periods=("2026-10", "2026-11"), first="revenue", only=only)
    s = calls["t0"].summary
    assert (part.value_a, part.value_b) == (s["value_a"], s["value_b"]) and part.metric == "Pune: revenue"
    assert share.value_a == pytest.approx(100 * s["value_a"] / 1000) and share.metric == "Pune: share of revenue"
    assert rest[0].metric == "revenue" and len(rest) == 2
    split = run_tool("breakdown_by", {"metric": "revenue", "dimension": "city", **OCT_NOV, "filters": {"city": "Pune"}}, tiny_context, tiny_db)
    assert split.rows[0]["share_of_segment_a_pct"] == 100
    assert asked_part(SimpleNamespace(results_by_id={"t2": calls["t2"], "t0": calls["t0"]}, plan=run.plan)) is None


def test_an_average_gets_a_bridge_of_effects_never_of_its_groups_own_changes(tiny_db, tiny_context):
    r = run_tool("breakdown_by", {"metric": "avg_order_value", "dimension": "city", **OCT_NOV}, tiny_context, tiny_db)
    wrong = ChartSpec(finding=1, chart_type="waterfall", source="t1", x="segment", y=["change"], title="x")
    assert "don't add up" in check_spec(wrong, {"t1": r})
    spec = default_spec(1, "t1", r)
    assert spec.chart_type == "waterfall" and spec.y == ["effect_on_total"]
    bars = bridge(spec, r)
    assert (bars[0]["value"], bars[-1]["value"]) == (250, 300)
    assert 250 + sum(b["value"] for b in bars[1:-1]) == pytest.approx(300, abs=0.01)


def test_a_chart_of_part_of_the_data_says_which_part(tiny_db, tiny_context):
    r = run_tool("trend", {"metric": "order_count", "start": "2026-10", "end": "2026-11", "grain": "month",
                           "filters": {"city": "Pune"}}, tiny_context, tiny_db)
    assert default_spec(1, "t1", r).title.endswith("(city Pune)")
    r.args["filters"] = {"delivery_result": "Late"}
    assert title_with_filter("Orders peaked in late November", r) != "Orders peaked in late November"
    r.args["metric"] = "order_count"
    assert title_with_filter("São Paulo drives the rise in late orders", r) == "São Paulo drives the rise in late orders"
    r.args["filters"] = {"city": "Pune"}
    assert title_with_filter("Orders in Pune jumped", r) == "Orders in Pune jumped"     # already said


def test_latest_complete_months(tiny_db, tiny_context):
    # The tiny data stops on 5 November, so November is incomplete: compare September with October.
    assert latest_complete_months(tiny_context, tiny_db) == ("2026-09", "2026-10")


def test_hover_shows_formatted_numbers_in_dark_text(tiny_db, tiny_context):
    """The hover box had white text on white in dark mode, and raw numbers like 8686220.6."""
    results = results_for(tiny_db, tiny_context)
    bars = build_figure(default_spec(1, "t2", results["t2"]), results["t2"], "currency")
    assert bars.layout.hoverlabel.font.color == "#3A4558"              # text colour set, never inherited
    assert "%{customdata}" in bars.data[0].hovertemplate                # hover shows the formatted value
    waterfall = build_figure(default_spec(1, "t3", results["t3"]), results["t3"], "currency")
    assert list(waterfall.data[0].customdata)[0] == "1,000"
    line = build_figure(default_spec(1, "t4", results["t4"]), results["t4"])
    assert line.data[0].customdata[0][0] == "Oct 2026"
    config = plotly_config("Pune lost the most revenue!")
    assert config["toImageButtonOptions"] == {"format": "png", "filename": "pune_lost_the_most_revenue", "scale": 2}


def test_tables_show_formatted_numbers(tiny_db, tiny_context):
    results = results_for(tiny_db, tiny_context)
    delhi = next(r for r in formatted_rows(results["t2"], tiny_context) if r["segment"] == "Delhi")
    assert (delhi["value_a"], delhi["change"], delhi["pct_change"]) == ("700", "+700", "+100.0%")
    rows = formatted_rows(results["t3"], tiny_context)
    assert rows[0]["value_a"] == "4"                                     # the count row is a count
    assert rows[0]["effect_on_total"].startswith(("+", "-", "0"))


def test_chart_size_fits_the_number_of_bars(tiny_db, tiny_context):
    """A two-bar comparison is a small chart with slim bars; lines use the full width."""
    from dashboard.charts import bar_gap, figure_size
    results = results_for(tiny_db, tiny_context)
    two = build_figure(default_spec(1, "t1", results["t1"]), results["t1"], "currency")
    assert two.layout.width == 380 and two.layout.bargap == bar_gap(2) == 0.6
    many = ChartSpec(finding=1, chart_type="bar", source="t1", x="period", y=["value"], title="x")
    assert figure_size(many, 12)[0] == 900 and figure_size(many, 12)[0] > figure_size(many, 4)[0]
    assert build_figure(default_spec(1, "t4", results["t4"]), results["t4"]).layout.width is None


def test_bridge_folds_small_movers_into_other():
    from dashboard.charts import bridge
    rows = [{"segment": f"s{i}", "change": -10 + i} for i in range(9)]
    result = ToolResult(tool="breakdown_by", args={"period_a": "2026-10", "period_b": "2026-11"},
                        summary={"total_a": 100, "total_b": 100 + sum(r["change"] for r in rows)},
                        columns=["segment", "change"], rows=rows, row_count=9)
    spec = ChartSpec(finding=1, chart_type="waterfall", source="t1", x="segment", y=["change"], title="x")
    bars = bridge(spec, result)
    assert [b["label"] for b in bars][-2:] == ["Other (4)", "Nov 2026"]
    assert bars[-1]["top"] == bars[-2]["base"] or bars[-1]["top"] == bars[-2]["top"]   # the bridge lands on the new total


def test_a_query_by_month_reads_from_left_to_right_and_shares_as_percent():
    rows = [{"month": m, "late_share": v} for m, v in (("2017-11", 0.18), ("2017-09", 0.05), ("2017-10", 0.07))]
    r = ToolResult(tool="run_sql", args={"title": "Late share", "headers": {}}, columns=["month", "late_share"], rows=rows, row_count=3)
    spec = ChartSpec(finding=1, chart_type="bar", source="t1", x="month", y=["late_share"], title="Late share per month")
    fig = build_figure(spec, r, unit_for(spec, r))
    assert list(fig.data[0].x) == ["Sep 2017", "Oct 2017", "Nov 2017"] and list(fig.data[0].text) == ["5.0%", "7.0%", "18.0%"]
    assert fig.data[0].marker.color == (SLATE, SLATE, NAVY)
    assert [row["late_share"] for row in formatted_rows(r)] == ["18.0%", "5.0%", "7.0%"]
    r.rows = [{"month": "2018-04", "late_share": 6.0}, {"month": "2018-05", "late_share": 6.5}]     # already out of 100
    assert unit_for(spec, r) == "" and build_figure(spec, r).data[0].marker.color == (SLATE, NAVY)


def test_the_legend_names_the_periods():
    r = ToolResult(tool="mix_vs_rate", args={"metric": "score", "period_a": "2017-10", "period_b": "2017-11"},
                   columns=["segment", "rate_a", "rate_b", "share_a_pct"], row_count=1,
                   rows=[{"segment": "Late", "rate_a": 2.5, "rate_b": 2.2, "share_a_pct": 4.0}])
    spec = ChartSpec(finding=1, chart_type="bar", source="t1", x="segment", y=["rate_a", "rate_b"], title="Score")
    assert [bar.name for bar in build_figure(spec, r).data] == ["Oct 2017", "Nov 2017"]
    assert series_names(spec.model_copy(update={"y": ["rate_a", "share_a_pct"]}), r) == ["Oct 2017", "Share, Oct 2017"]


def test_a_few_stray_records_are_not_a_month(tmp_path, tiny_context):
    rows = {"2018-05": 6873, "2018-06": 6167, "2018-07": 6292, "2018-08": 6512, "2018-09": 16, "2018-10": 4}
    assert without_empty_edges(rows)[-1] == "2018-08" and part_months(rows) == ["2018-09", "2018-10"]
    assert part_months({**rows, "2018-06": 3}) == ["2018-09", "2018-10"]          # a gap in the middle is news, not an edge
    assert without_empty_edges({"2018-08": 500, "2018-09": 1}) == ["2018-08", "2018-09"]   # too few months to judge


def test_a_rise_in_late_orders_is_bad_news():
    card = lambda metric, change: KPI(metric=metric, description="", unit="count", period_a="", period_b="", value_a=1, value_b=1, pct_change=change)
    assert card("Late: order count", 44.8).bad and not card("Late: order count", -5.0).bad
    assert card("revenue", -5.0).bad and not card("latest_revenue", 5.0).bad and not card("revenue", None).bad
