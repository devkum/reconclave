"""
Tests for finding causes (tools/cause_tools.py), one date for a whole analysis and joins through a middle table
(tools/base.py), helper columns, and the checks that the pieces of a finding fit together (core/consistency.py).

The data: a shop with reviews. Late orders get bad scores, and in November there are many more of them after a
sales peak on 24 November. Reviews are written days after the order, often in the next month, and the customer's
state is two joins away from the review.
"""

from datetime import date, timedelta

import duckdb
import pytest

from agents.analytics_agent import SUBMIT, complete_plan, propose_plan, run_analysis
from core import cleaning, database
from core.causes import check_causes, measured_share, settle_verdicts
from core.consistency import cause_problems, date_problem, part_problem, unexplained_note
from core.semantic_checks import check_context
from dashboard.charts import build_figure, chart_rows, default_spec
from dashboard.tables import finding_tables, shown_columns
from reports.slides import excel_format
from schemas.analysis import AnalysisPlan, AnalysisResult, CauseVerdict, Finding, PossibleCause
from schemas.context import DatasetContext
from tests.fakes import FakeLLM, tool
from tools.base import ToolError, ToolResult, join_path
from tools.registry import run_tool
from tools.stats_tools import own_moves

BY_ORDER_DATE = "orders.ordered_at"
OCT_NOV = {"period_a": "2026-10", "period_b": "2026-11"}
SCORE = {"metric": "avg_score", **OCT_NOV}
CONTEXT = {
    "domain_summary": "A shop with reviews.",
    "tables": [
        {"table": "orders", "grain": "one row per order", "description": "Orders", "time_column": "ordered_at"},
        {"table": "customers", "grain": "one row per customer", "description": "Customers", "time_column": None},
        {"table": "reviews", "grain": "one row per review", "description": "Reviews", "time_column": "written_at"},
        {"table": "payments", "grain": "one row per payment", "description": "Payments", "time_column": BY_ORDER_DATE},
    ],
    "columns": [{"table": t, "column": c, "role": r, "description": c} for t, c, r in [
        ("orders", "order_id", "id"), ("orders", "customer_id", "id"), ("orders", "ordered_at", "timestamp"),
        ("orders", "promised", "timestamp"), ("orders", "arrived", "timestamp"), ("customers", "customer_id", "id"),
        ("customers", "state", "dimension"), ("reviews", "review_id", "id"), ("reviews", "order_id", "id"),
        ("reviews", "score", "measure"), ("reviews", "written_at", "timestamp"), ("payments", "order_id", "id"),
        ("payments", "method", "dimension"), ("payments", "amount", "measure")]],
    "relationships": [
        {"from_table": "orders", "from_column": "customer_id", "to_table": "customers", "to_column": "customer_id"},
        {"from_table": "reviews", "from_column": "order_id", "to_table": "orders", "to_column": "order_id"},
        {"from_table": "payments", "from_column": "order_id", "to_table": "orders", "to_column": "order_id"}],
    "metrics": [
        {"name": "avg_score", "description": "Average review score", "table": "reviews", "expression": "AVG(score)",
         "unit": "score", "additive": False},
        {"name": "order_count", "description": "Orders", "table": "orders", "expression": "COUNT(*)", "unit": "count",
         "additive": True},
        {"name": "paid", "description": "Money paid", "table": "payments", "expression": "SUM(amount)", "unit": "currency",
         "additive": True}],
    "default_grain": "month", "date_rules": [],
    "derived": [{"table": "orders", "name": "delivery_result", "description": "Late or on time",
                 "expression": "CASE WHEN CAST(arrived AS DATE) > CAST(promised AS DATE) THEN 'Late' ELSE 'On time' END"}],
}


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    """(database, semantic layer), with the clean tables built."""
    path = tmp_path_factory.mktemp("causes") / "shop.duckdb"
    orders, reviews, payments = [], [], []
    day, n = date(2026, 10, 1), 0
    while day < date(2026, 12, 1):
        for i in range(60 if day == date(2026, 11, 24) else 10):
            n += 1
            late = i % 10 == 0 if day.month == 10 else i % 10 < 4   # 10% late in October, 40% in November
            orders.append((f"O{n}", f"C{n % 8}", day, day + timedelta(days=5), day + timedelta(days=9 if late else 4)))
            reviews.append((f"R{n}", f"O{n}", 1 if late else 5, day + timedelta(days=12)))
            payments.append((f"O{n}", "card", 100.0))
        day += timedelta(days=1)
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE orders (order_id VARCHAR, customer_id VARCHAR, ordered_at DATE, promised DATE, arrived DATE)")
        con.execute("CREATE TABLE customers (customer_id VARCHAR, state VARCHAR)")
        con.execute("CREATE TABLE reviews (review_id VARCHAR, order_id VARCHAR, score INTEGER, written_at DATE)")
        con.execute("CREATE TABLE payments (order_id VARCHAR, method VARCHAR, amount DOUBLE)")
        con.executemany("INSERT INTO orders VALUES (?, ?, ?, ?, ?)", orders)
        con.executemany("INSERT INTO customers VALUES (?, ?)", [(f"C{i}", "North" if i < 3 else "South") for i in range(8)])
        con.executemany("INSERT INTO reviews VALUES (?, ?, ?, ?)", reviews)
        con.executemany("INSERT INTO payments VALUES (?, ?, ?)", payments)
    context = DatasetContext.model_validate(CONTEXT)
    cleaning.rebuild([], path, derived=context.derived)
    return path, context


def run(shop, name, by=BY_ORDER_DATE, **args) -> ToolResult:
    result = run_tool(name, args, shop[1].dated_by(by), shop[0])
    assert not result.error, result.error
    return result


def finding(numbers: list[tuple[float, str]], headline="Late orders explain the drop.", confidence="established") -> Finding:
    return Finding(headline=headline, detail="", confidence=confidence,
                   numbers=[{"value": v, "label": "x", "evidence": e} for v, e in numbers])


# --- One date, and joins through a middle table -------------------------------------------------------------------

def test_the_date_you_ask_for_decides_the_month(shop):
    own, by_order = run(shop, "compare_periods", by="", **SCORE), run(shop, "compare_periods", **SCORE)
    assert own.summary["dated_by"] == "reviews.written_at" and by_order.summary["dated_by"] == BY_ORDER_DATE
    assert by_order.summary["value_a"] == 4.6 and by_order.summary["value_b"] == pytest.approx(3.4)
    assert own.summary["change"] != by_order.summary["change"]      # reviews of October orders written in November
    # a table without a date of its own takes its parent's; an unknown date changes nothing
    assert run(shop, "compare_periods", by="", metric="paid", **OCT_NOV).summary["value_a"] == 31000
    assert shop[1].dated_by("orders.nope").analysis_date == ""


def test_a_group_two_joins_away_is_reached_without_double_counting(shop):
    assert join_path(shop[1], "reviews", "customers") == [("order_id", "orders", "order_id"), ("customer_id", "customers", "customer_id")]
    with pytest.raises(ToolError, match="can match several rows"):
        join_path(shop[1], "customers", "payments")                 # one customer, many payments: not a lookup
    r = run(shop, "mix_vs_rate", dimension="customers.state", **SCORE)
    assert {x["segment"] for x in r.rows} == {"North", "South"}
    assert sum(x["total_effect"] for x in r.rows) == pytest.approx(r.summary["change"], abs=0.001)


def test_helper_columns_are_checked_and_built(shop):
    path, context = shop
    with database.get_reader(path) as con:
        assert check_context(context, con).ok
        assert {r[0] for r in con.execute("SELECT DISTINCT delivery_result FROM clean_orders").fetchall()} == {"Late", "On time"}
        for name, expression, problem in [
                ("bad", "nope > 1", "not valid"), ("number", "EXTRACT(day FROM ordered_at)", "text labels"),
                ("same", "CASE WHEN TRUE THEN 'a' END", "1 different"), ("order_id", "'a'", "name of another column")]:
            wrong = context.model_copy(deep=True)
            wrong.derived[0].name, wrong.derived[0].expression = name, expression
            assert problem in check_context(wrong, con).errors[0]


# --- The scan -----------------------------------------------------------------------------------------------------

def test_the_scan_finds_the_cause_without_being_told(shop):
    r = run(shop, "find_causes", **SCORE)
    top = r.rows[0]
    assert (top["factor"], top["group"], top["explained_pct"]) == ("delivery_result", "Late", 100)
    assert top["change_without"] == 0                               # on-time orders scored the same in both months
    state = next(x for x in r.rows if x["factor"] == "state")
    assert state["beyond_size_pct"] < 10                            # both states moved alike: size alone explains nothing
    assert r.summary["unusual_days"][0]["day"] == "2026-11-24"
    assert {m["metric"] for m in r.summary["other_metrics"]} == {"order_count", "paid"}
    assert "payments.method" in r.summary["not_scanned"]


def test_when_nothing_stands_out_the_rest_is_called_unexplained(shop):
    context = shop[1].model_copy(deep=True)
    context.derived = []                                            # without the helper column the cause is invisible
    r = run_tool("find_causes", SCORE, context.dated_by(BY_ORDER_DATE), shop[0])
    assert r.summary["top_explained_pct"] < 50 and "still unexplained" in r.note
    assert "still unexplained" in unexplained_note({"t1": r})
    assert unexplained_note({"t1": run(shop, "find_causes", **SCORE)}) == ""


# --- Do the pieces fit together? ----------------------------------------------------------------------------------

STATE_SQL = ("SELECT c.state AS state, SUM(CASE WHEN {date} >= DATE '2026-11-01' THEN r.score ELSE 0 END) / 350.0 - "
             "SUM(CASE WHEN {date} < DATE '2026-11-01' THEN r.score ELSE 0 END) / 310.0 AS effect FROM clean_reviews r "
             "JOIN clean_orders o ON o.order_id = r.order_id JOIN clean_customers c ON c.customer_id = o.customer_id GROUP BY 1")


def test_parts_must_add_up_to_the_change_and_averages_are_not_split_by_hand(shop):
    by_state = run(shop, "run_sql", sql=STATE_SQL.format(date="o.ordered_at"), title="Effect by state")
    context, value = shop[1].dated_by(BY_ORDER_DATE), by_state.rows[0]["effect"]
    cites = finding([(value, "t2")])
    wrong_total = {"t1": run(shop, "compare_periods", by="", **SCORE), "t2": by_state}
    assert "add up to" in part_problem(cites, wrong_total, context)
    same_total = {"t1": run(shop, "compare_periods", **SCORE), "t2": by_state}
    assert "by hand" in part_problem(cites, same_total, context)
    right_tool = {**same_total, "t2": run(shop, "mix_vs_rate", dimension="customers.state", **SCORE)}
    assert part_problem(finding([(right_tool["t2"].rows[0]["total_effect"], "t2")]), right_tool, context) == ""


def test_one_finding_uses_one_date(shop):
    by_state = run(shop, "run_sql", sql=STATE_SQL.format(date="o.ordered_at"), title="Effect by state")
    results = {"t1": run(shop, "compare_periods", by="", **SCORE), "t2": by_state}
    both = finding([(results["t1"].summary["change"], "t1"), (by_state.rows[0]["effect"], "t2")])
    assert "reviews.written_at" in date_problem(both, results, shop[1])
    results["t1"] = run(shop, "compare_periods", **SCORE)
    assert date_problem(both, results, shop[1]) == ""


def answer(**extra) -> dict:
    return {"answer": "Late orders.", "findings": [], "caveats": [], "not_established": [], "next_questions": [], **extra}


def test_every_possible_cause_gets_a_verdict(shop):
    plan = AnalysisPlan(question="Why?", steps=[{"step": "Size it", "tool": "compare_periods"}],
                        possible_causes=[{"cause": "Late orders", "test": "Split by delivery result."}])
    complete_plan(plan, shop[1])
    assert [s.tool for s in plan.steps] == ["compare_periods", "find_causes"]
    supported = {"number": 1, "cause": "Late orders", "verdict": "supported", "reason": "No drop without them.", "evidence": ["t1"],
                 "group": "delivery_result = Late"}
    context = shop[1].dated_by(BY_ORDER_DATE)
    llm = FakeLLM(turns=[[tool(SUBMIT, answer())], [tool("find_causes", SCORE)], [tool(SUBMIT, answer(causes=[supported]))]])
    done = run_analysis("Why?", plan, context, llm, "fake", shop[0])
    sent_back = llm.chat_requests[1]["messages"][-1]["content"][0]["content"]
    assert "never run" in sent_back and "Possible cause 1 has no verdict" in sent_back
    assert done.stopped == "submitted" and done.unanswered == []
    # Still missing after the second chance: the reviewer sees it as unanswered, and can continue the analysis.
    llm = FakeLLM(turns=[[tool(SUBMIT, answer())], [tool(SUBMIT, answer())]])
    assert len(run_analysis("Why?", plan, context, llm, "fake", shop[0]).unanswered) == 2
    unproven = AnalysisResult.model_validate(answer(causes=[{**supported, "evidence": ["t9"]}]))
    assert "without a tool result" in cause_problems(unproven, plan, done.results_by_id)[0]


WHY = {"question": "Why did the score fall?", "steps": [{"step": "Size it", "tool": "compare_periods"}], "metric": "avg_score",
       "date_column": BY_ORDER_DATE, **OCT_NOV}


def cause(text="Late orders annoyed buyers.", **extra) -> dict:
    return {"cause": text, "expect": "The drop goes away without late orders.", "test": "Leave out late orders.",
            "columns": ["orders.delivery_result"], **extra}


def test_claude_gets_the_facts_before_it_lists_causes(shop):
    wrong_date = cause("Reviews are dated later.", columns=["avg_score", "reviews.written_at"])
    llm = FakeLLM(answers=[WHY, {"causes": [wrong_date, cause()]}, {"causes": [cause()]}])
    plan = propose_plan("Why did the score fall?", shop[1], llm, "fake", shop[0])
    size, spike, moved = plan.facts
    assert size.startswith("Avg score went from 4.60 in Oct 2026 to 3.40 in Nov 2026")
    assert "24 Nov 2026 was unusual: 60 reviews" in spike and "order count" in moved
    assert size in llm.prompts[1] and "Late" not in " ".join(plan.facts)   # the facts don't give the answer away
    assert "is settled" in llm.prompts[1] and "not a cause" in llm.prompts[2]   # sent back once
    assert [c.cause for c in plan.possible_causes] == ["Late orders annoyed buyers."]
    # Without a list the plan still stands.
    broke = FakeLLM(answers=[WHY], cost_per_call=1.0)
    assert propose_plan("Why?", shop[1], broke, "fake", shop[0]).possible_causes == []


def test_code_checks_the_list_of_causes(shop):
    plan = AnalysisPlan.model_validate(WHY)
    causes = [PossibleCause(**c) for c in [
        cause("Drivers went on strike.", columns=["drivers.strike_day"]),
        cause("A shift in customers.state hurt avg_score.", columns=["state"]),
        cause("The dates moved.", columns=["reviews.written_at"]),
        cause("Parcels took longer.", columns=["orders.arrived", "orders.promised"]),
        *[cause(f"Reason {n}.") for n in range(6)]]]
    kept, problems, dropped = check_causes(causes, plan, shop[1])
    assert len(kept) == 5 and kept[0].cause == "A shift in state hurt avg score." and kept[0].columns == ["customers.state"]
    assert kept[1].cause == "Parcels took longer."           # dates of another table are facts, not a choice of date
    assert any("The dates moved." in d for d in dropped) and len(problems) == 1
    alone, _, _ = check_causes(causes[:1], plan, shop[1])
    assert not alone[0].testable and alone[0].test == "This data has no strike day."


def test_supported_needs_a_measured_effect(shop):
    plan = AnalysisPlan.model_validate({**WHY, "possible_causes": [cause()]})
    results = {"t1": run(shop, "find_causes", **SCORE),
               "t2": run(shop, "mix_vs_rate", **SCORE, dimension="orders.delivery_result"),
               "t3": run(shop, "find_causes", **SCORE, filters={"state": "North"})}

    def verdict(group, word="supported", number=0) -> CauseVerdict:
        return CauseVerdict(number=number, cause=group or "Something", verdict=word, reason="r", evidence=["t1"], group=group)
    share = lambda group, number=0: measured_share(verdict(group, number=number), plan, results)
    assert share("delivery_result = Late") == share("Late", 1) == 100
    assert share("orders.delivery_result") == 100            # the shift in mix, from mix_vs_rate
    assert share("state = North") < 25 and share("state = West") is None and share("") is None
    result = AnalysisResult.model_validate(answer(causes=[v.model_dump() for v in (
        verdict("delivery_result = Late", number=1), verdict("state = North"), verdict(""),
        verdict("delivery_result = Late", "ruled_out"))]))
    problems = cause_problems(result, plan, results)
    assert ["minor" in problems[0], "no result measures" in problems[1], "Look again" in problems[2]] == [True] * 3
    settle_verdicts(result, plan, results)
    assert [c.verdict for c in result.causes] == ["supported", "minor", "not_measured", "ruled_out"]
    assert result.causes[0].explains_pct == 100


def test_a_finding_by_another_date_goes_back(shop):
    by_review = run(shop, "run_sql", title="By review month", headers={"score": "Score"}, sql=(
        "SELECT AVG(score) AS score FROM reviews WHERE written_at >= DATE '2026-11-01'"))
    f = finding([(by_review.rows[0]["score"], "t1")], "The drop is smaller by review date.")
    assert "The plan settles" in date_problem(f, {"t1": by_review}, shop[1].dated_by(BY_ORDER_DATE))
    assert date_problem(f, {"t1": by_review}, shop[1]) == ""


def test_a_small_cause_cant_be_the_established_reason(shop):
    context = shop[1].model_copy(deep=True)
    context.derived = []
    plan = AnalysisPlan(question="Why?", steps=[{"step": "Scan", "tool": "find_causes"}])

    def claims(messages):
        return [tool(SUBMIT, answer(findings=[finding([(-1.2, "t1")], "The South explains the drop.").model_dump()]))]
    llm = FakeLLM(turns=[[tool("find_causes", SCORE)], claims, claims])
    done = run_analysis("Why?", plan, context.dated_by(BY_ORDER_DATE), llm, "fake", shop[0])
    assert done.result.findings[0].confidence == "likely" and done.provenance[0].kind == "unexplained"
    assert done.result.caveats[0].startswith("Most of the change is still unexplained")


# --- Header retries and tables --------------------------------------------------------------------------------------

def test_a_header_retry_costs_no_tool_call(shop):
    long = {"sql": "SELECT COUNT(*) AS orders FROM clean_orders", "title": "Orders",
            "headers": {"orders": "All of the orders that customers placed"}}
    plan = AnalysisPlan(question="How many?", question_type="snapshot", steps=[{"step": "Count", "tool": "run_sql"}])
    llm = FakeLLM(turns=[[tool("run_sql", long)], [tool("run_sql", {**long, "headers": {"orders": "Orders (all of them, every status)"}})],
                         [tool(SUBMIT, answer())]])
    done = run_analysis("How many?", plan, shop[1], llm, "fake", shop[0])
    assert done.tool_calls[0].result.free_retry and not done.tool_calls[1].result.error
    assert (len(done.tool_calls), done.used) == (2, 1)
    assert done.tool_calls[1].result.args["headers"]["orders"] == "Orders"   # the bracket went first


def test_a_table_never_hides_what_the_finding_cites():
    columns = ["state", "a", "b", "c", "d", "e", "f", "effect"]
    rows = [{**dict.fromkeys(columns[1:-1], 4), "state": f"S{i}", "a": 3.89, "effect": -0.01 * i} for i in range(1, 21)]
    r = ToolResult(tool="run_sql", args={"title": "By state", "headers": {}}, columns=columns, rows=rows, row_count=20)
    assert shown_columns(r, {"effect"}) == ["state", "a", "b", "c", "d", "effect"]
    t = finding_tables(finding([(-0.17, "t1")]), {"t1": r})[0]
    assert t.header[-1] == "Effect" and any(row[0] == "S17" and row[-1] == "-0.17" for row in t.rows)


def test_the_tables_of_a_scan_follow_the_numbers_cited(shop):
    r = run(shop, "find_causes", **SCORE)
    share = r.rows[0]["share_b_pct"]
    groups = finding_tables(finding([(share, "t1")]), {"t1": r}, shop[1])[0]
    assert groups.header[0] == "Left out" and groups.rows[1][0] == "Late (delivery result)"
    assert groups.note.endswith("Months by ordered date.")
    day = r.summary["unusual_days"][0]
    days = finding_tables(finding([(day["rows"], "t1"), (day["times_typical"], "t1")]), {"t1": r}, shop[1])
    assert any(t.rows[0][0] == "24 Nov 2026" for t in days)


def test_the_chart_of_a_scan_draws_only_groups_that_explain_something():
    result = ToolResult(tool="find_causes", args={"metric": "score"}, columns=["factor", "group", "explained_pct"], rows=[
        {"factor": "delivery", "group": "Late", "explained_pct": 78.1},
        {"factor": "state", "group": "RJ", "explained_pct": 22.6},
        {"factor": "unusual_days", "group": "2017-11-24, 2017-11-25, 2017-11-26", "explained_pct": 32.2},
        {"factor": "state", "group": "SP", "explained_pct": 0.0}])
    spec = default_spec(1, "t1", result)
    assert [r["group"][:4] for r in chart_rows(spec, result)] == ["Late", "2017", "RJ"]
    assert list(build_figure(spec, result).data[0].x) == ["Late", "24 Nov 2017 + 2 days", "RJ"]


def test_small_effects_keep_enough_decimals_on_charts():
    result = ToolResult(tool="mix_vs_rate", args={"metric": "score", "dimension": "state"}, columns=["segment", "total_effect"],
                        rows=[{"segment": "RJ", "total_effect": -0.0712}, {"segment": "SP", "total_effect": -0.0329}])
    assert list(build_figure(default_spec(1, "t1", result), result).data[0].text) == ["-0.071", "-0.033"]
    assert excel_format([-0.0712, -0.0329], "") == "0.000" and excel_format([4.11, 3.9], "") == "0.00"
    assert excel_format([12, 40], "count") == "#,##0"


# --- What a group really explains -----------------------------------------------------------------------------------

def test_one_groups_part_is_its_mix_and_its_own_change_together(shop):
    late = run(shop, "mix_vs_rate", dimension="orders.delivery_result", **SCORE)
    row = next(x for x in late.rows if x["segment"] == "Late")
    assert row["explained_pct"] == pytest.approx(100 * row["total_effect"] / late.summary["change"], abs=0.1)
    assert "all the groups together" in late.note
    assert own_moves([{"segment": "Late", "rate_a": 2.52, "rate_b": 2.18, "share_b_pct": 12},
                      {"segment": "On time", "rate_a": 4.18, "rate_b": 4.15, "share_b_pct": 88}]) == ["Late: 2.52 to 2.18"]


def test_a_tiny_group_never_leads_because_its_own_average_jumped(shop):
    result = run(shop, "breakdown_by", dimension="customers.state", **SCORE)
    assert result.rows[0]["segment"] == result.summary["biggest_effect_segment"] == "South"     # 5 of 8 customers
    table = finding_tables(finding([(result.rows[0]["effect_on_total"], "t1")]), {"t1": result}, shop[1])[0]
    assert table.header[-1] == "Effect on total" and table.rows[-1][0] == "Total"
    assert "South moved it most" in table.driver


def test_a_split_that_cannot_work_never_sounds_like_a_missing_approval(shop):
    result = run_tool("breakdown_by", {"metric": "avg_score", "dimension": "payments.method", **OCT_NOV},
                      shop[1].dated_by(BY_ORDER_DATE), shop[0])
    assert "can match several rows" in result.error and "never advise approving" in result.error
    scan = run(shop, "find_causes", **SCORE)
    assert "several rows of payments" in scan.summary["not_scanned"]["payments.method"]
