"""
Tests for finding causes (tools/cause_tools.py), one date for a whole analysis and joins through a middle table
(tools/base.py), helper columns, and the checks that the pieces of a finding fit together (core/consistency.py).

The data: a shop with reviews. Late orders get bad scores, and in November there are many more of them after a
sales peak on 24 November. Reviews are written days after the order, often in the next month, and the customer's
state is two joins away from the review.
"""

import shutil
from datetime import date, timedelta
from types import SimpleNamespace

import duckdb
import pytest

import orchestrator
from agents.analytics_agent import SUBMIT, complete_plan, propose_plan, run_analysis
from agents.report_agent import check_draft
from core import cleaning, database
from core.causes import check_causes, fact_lines, fair_verdict, measured_share, settle_verdicts
from core.claims import missing_problem, ranking_problem
from core.consistency import cause_problems, date_problem, fit_issues, missed_event, part_problem, unexplained_note
from core.query_checks import on_clean_tables
from core.semantic_checks import check_context
from dashboard.charts import build_figure, chart_rows, default_spec
from dashboard.stats_tables import groups_table
from dashboard.tables import finding_tables, shown_columns
from reports.builder import cause_rows
from reports.slides import excel_format
from schemas.analysis import AnalysisPlan, AnalysisResult, CauseVerdict, Finding, PossibleCause
from schemas.context import DatasetContext
from schemas.report import ChartSpec, ReportDraft
from tests.fakes import FakeLLM, tool
from tools.base import ToolError, ToolResult, join_path
from tools.cause_tools import change_facts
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
    assert r.summary["best_group_per_split"]["delivery_result"] == {"group": "Late", "explained_pct": 100, "beyond_size_pct": 60}
    assert not any(c in str(groups_table("t1", r, shop[1]).rows) for c in ("card", "North", "South"))   # they moved like the rest
    assert "not_scanned" not in r.summary       # payments are on the many side, and are still measured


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
    return {"answer": "The score fell from 4.6 to 3.4 because of late orders.",
            "other_numbers": [{"value": v, "label": "score", "evidence": "t1"} for v in (4.6, 3.4)], "findings": [], "caveats": [], "not_established": [], "next_questions": [], **extra}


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


def test_a_metric_name_that_does_not_exist_is_corrected(shop):
    """"Late orders" is a part of a metric. The facts must not go missing without anyone noticing."""
    late = {**WHY, "question": "Why did late orders rise?", "metric": "late orders", "date_column": ""}
    target = {"metric": "order_count", "part": "delivery_result = Late", **OCT_NOV}
    ask = lambda *answers: FakeLLM(answers=[late, *answers, {"causes": [cause()]}])
    llm = ask(target)
    plan = propose_plan(late["question"], shop[1], llm, "fake", shop[0])
    assert llm.stages == ["analysis_plan", "plan_target", "possible_causes"] and "Unknown metric 'late orders'" in llm.prompts[1]
    assert (plan.metric, plan.filters, plan.facts_problem) == ("order_count", {"delivery_result": "Late"}, "")
    scan = run(shop, "compare_periods", metric="order_count", **OCT_NOV, filters=plan.filters).summary
    assert plan.facts[0].startswith(f"Order count (delivery result Late) went from {scan['value_a']} in Oct 2026 to {scan['value_b']} in Nov")
    assert f"to {scan['share_of_all_b_pct']:.1f}%" in plan.facts[1] and plan.facts[0] in llm.prompts[2]
    # Still wrong after that, or nothing fits: the reviewer reads why, and Claude knows it has no facts.
    for answer_, says in (({**target, "part": "delivery_result = late"}, "Values in these periods: Late, On time"),
                          ({**target, "metric": "late parcels"}, "Unknown metric 'late parcels'"), ({"metric": ""}, "None of the approved metrics")):
        llm = ask(answer_)
        plan = propose_plan(late["question"], shop[1], llm, "fake", shop[0])
        assert plan.facts == [] and says in plan.facts_problem and plan.facts_problem in llm.prompts[2]
        assert plan.possible_causes and plan.metric in ("order_count", "")
    # A plan that names everything right costs no extra call.
    fine = FakeLLM(answers=[WHY, {"causes": [cause()]}])
    assert propose_plan("Why?", shop[1], fine, "fake", shop[0]).facts and "plan_target" not in fine.stages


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
    assert ["moved like all the others" in problems[0], "no result measures" in problems[1], "look again" in problems[2]] == [True] * 3
    settle_verdicts(result, plan, results)
    assert [c.verdict for c in result.causes] == ["supported", "ruled_out", "not_measured", "ruled_out"]
    assert result.causes[0].explains_pct == 100
    assert cause_rows(SimpleNamespace(result=result))[0]["explains"] == "100% (Late)"
    peak = AnalysisResult.model_validate(answer(causes=[verdict("delivery_result = Late", "not_measured").model_dump()]))
    settle_verdicts(peak, plan, results)
    assert (peak.causes[0].verdict, peak.causes[0].explains_pct) == ("not_measured", None)      # code never raises a verdict
    assert not cause_problems(peak, plan, results)[1:]
    own = {**results, "t4": run(shop, "run_sql", title="By buyer", sql="SELECT COUNT(*) AS orders FROM orders")}
    by_columns = plan.model_copy(update={"possible_causes": [PossibleCause(cause="New buyers", columns=["customers.state"], expect="x")]})
    for evidence, found in ((["t1"], True), (["t1", "t4"], False)):     # tested by its own query: no other group's share
        v = verdict("", "minor", 1).model_copy(update={"evidence": evidence})
        assert (measured_share(v, by_columns, own) is not None) is found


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
                         [tool(SUBMIT, answer(other_numbers=[], answer="Many."))]])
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
        {"factor": "delivery", "group": "Late", "explained_pct": 78.1, "beyond_size_pct": 66.0},
        {"factor": "state", "group": "RJ", "explained_pct": 22.6, "beyond_size_pct": 8.6},
        {"factor": "unusual_days", "group": "2017-11-24, 2017-11-25, 2017-11-26", "explained_pct": 32.2, "beyond_size_pct": 5.2},
        {"factor": "state", "group": "SP", "explained_pct": 0.0, "beyond_size_pct": 0.0},
        {"factor": "seller", "group": "SP", "explained_pct": 44.2, "beyond_size_pct": 0.0}])   # big, and moved like the rest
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


def test_a_split_on_the_many_side_counts_each_row_once(shop, tmp_path):
    """One order, two payments: the review goes to the method they share, or to "(several)", never to both."""
    path = tmp_path / "several.duckdb"
    shutil.copy(shop[0], path)
    with duckdb.connect(str(path)) as con:
        con.execute("INSERT INTO payments SELECT order_id, 'voucher', 5 FROM reviews WHERE CAST(SUBSTR(order_id, 2) AS INT) % 4 = 0")
    context = shop[1].dated_by(BY_ORDER_DATE)
    cleaning.rebuild([], path, derived=context.derived)
    split = run_tool("breakdown_by", {"metric": "avg_score", "dimension": "payments.method", **OCT_NOV}, context, path)
    total = run_tool("compare_periods", SCORE, context, path)
    assert {x["segment"] for x in split.rows} == {"card", "(several)"}
    assert sum(x["rows_a"] for x in split.rows) == total.rows[0]["row_count"]
    assert sum(x["effect_on_total"] for x in split.rows) == pytest.approx(total.summary["change"], abs=0.001)


def test_a_far_split_works_inside_one_state(shop, tmp_path):
    """A filter and a split that take different ways from the review: customers one way, items and products the other."""
    path = tmp_path / "products.duckdb"
    shutil.copy(shop[0], path)
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE items AS SELECT order_id, 'P' || (CAST(SUBSTR(order_id, 2) AS INT) % 3) AS product_id FROM reviews")
        con.execute("CREATE TABLE products AS SELECT DISTINCT product_id, 'kind ' || product_id AS kind FROM items")
    column = lambda t, c, r: {"table": t, "column": c, "role": r, "description": c}
    link = lambda a, c, b: {"from_table": a, "from_column": c, "to_table": b, "to_column": c}
    more = {"tables": [{"table": t, "grain": "one row", "description": t, "time_column": None} for t in ("items", "products")],
            "columns": [column("items", "order_id", "id"), column("items", "product_id", "id"), column("products", "product_id", "id"),
                        column("products", "kind", "dimension")],
            "relationships": [link("items", "order_id", "orders"), link("items", "product_id", "products")]}
    context = DatasetContext.model_validate(CONTEXT | {k: CONTEXT[k] + v for k, v in more.items()}).dated_by(BY_ORDER_DATE)
    cleaning.rebuild([], path, derived=context.derived)
    scan = run_tool("find_causes", {**SCORE, "filters": {"state": "North"}}, context, path)
    assert scan.error == "" and "kind" in scan.summary["best_group_per_split"]


# --- Claude's own queries -------------------------------------------------------------------------------------------

def test_a_custom_query_reads_the_cleaned_data(shop):
    late = run(shop, "run_sql", title="Late orders", sql="SELECT COUNT(*) AS late_orders FROM orders WHERE orders.delivery_result = 'Late'")
    assert late.rows[0]["late_orders"] > 0 and "clean_orders" in late.sql[0]      # a helper column only the clean table has
    tables = ["orders", "clean_orders"]
    assert on_clean_tables("SELECT o.id FROM orders o", tables) == "SELECT o.id FROM clean_orders AS o"
    named = on_clean_tables("WITH orders AS (SELECT * FROM orders) SELECT * FROM orders", tables)
    assert named == "WITH orders AS (SELECT * FROM clean_orders AS orders) SELECT * FROM orders"
    assert on_clean_tables("SELECT 1 FROM orders", ["orders"]) == "SELECT 1 FROM orders"


def test_a_join_that_repeats_rows_goes_back(shop, tmp_path):
    path = tmp_path / "twice.duckdb"
    shutil.copy(shop[0], path)
    with duckdb.connect(str(path)) as con:
        con.execute("INSERT INTO payments SELECT order_id, 'voucher', 5 FROM payments")
    cleaning.rebuild([], path, derived=shop[1].derived)
    ask = lambda sql: run_tool("run_sql", {"sql": sql, "title": "By method"}, shop[1], path)
    join = "FROM orders o JOIN payments p ON p.order_id = o.order_id"
    wrong = ask(f"SELECT p.method, COUNT(*) AS late_orders {join} GROUP BY 1")
    assert "counts the same order more than once" in wrong.error and wrong.free_retry
    assert "more than once" in ask(f"SELECT AVG(r.score) AS score {join} JOIN reviews r ON r.order_id = o.order_id").error
    with duckdb.connect(str(path)) as con:
        con.execute("DELETE FROM clean_reviews WHERE order_id IN ('O1', 'O2', 'O3')")
    days = "AVG(DATE_DIFF('day', o.ordered_at, p.paid_at))"       # one value per payment, though it also reads the order
    with duckdb.connect(str(path)) as con:
        con.execute("ALTER TABLE clean_payments ADD COLUMN paid_at DATE DEFAULT DATE '2026-12-01'")
    assert ask(f"SELECT {days} AS days {join}").error == ""
    left = "FROM orders o LEFT JOIN reviews r ON r.order_id = o.order_id"      # orders without a review repeat nothing
    assert ask(f"SELECT COUNT(o.order_id) AS orders, AVG(r.score) AS score {left}").error == ""
    for fine in (f"SELECT COUNT(DISTINCT o.order_id) AS orders {join}", f"SELECT COUNT(*) AS payments, SUM(p.amount) AS paid {join}",
                 f"SELECT AVG(CASE WHEN o.delivery_result = 'Late' THEN 1 ELSE 0 END) AS late_share {join}",
                 "WITH one AS (SELECT order_id, MIN(method) AS method FROM payments GROUP BY 1) SELECT one.method, COUNT(*) AS orders "
                 "FROM orders o JOIN one ON one.order_id = o.order_id GROUP BY 1",
                 "SELECT c.state, COUNT(*) AS orders FROM orders o JOIN customers c ON c.customer_id = o.customer_id GROUP BY 1"):
        assert ask(fine).error == "", fine


# --- Claims without a number ----------------------------------------------------------------------------------------

def test_fell_most_is_looked_up(shop):
    rows = [{"segment": s, "value_a": 4.1, "value_b": 4.1 + c, "change": c, "pct_change": 0, "effect_on_total": e, "rows_a": n, "rows_b": n}
            for s, c, e, n in (("RJ", -0.51, -0.071, 1000), ("ES", -0.56, -0.013, 170), ("PI", -1.06, -0.005, 23))]
    split = {"t1": ToolResult(tool="breakdown_by", args={"metric": "avg_score", "dimension": "customers.state"}, columns=list(rows[0]),
                              rows=rows, row_count=3)}
    look = lambda text: ranking_problem(text, split, shop[1])
    assert "ES fell most (-0.56)" in look("Rio de Janeiro's own score fell most.")      # not PI: 23 reviews say little
    assert look("Rio de Janeiro had the largest score drop.")
    assert look("Rio de Janeiro fell most, from 4.11 to 3.6, mainly through delivery delays.")   # the reason, not the subject
    assert look("Rio de Janeiro fell most because of delivery delays.")
    assert not look("Among delivery results, late orders fell most.") and not look("The biggest drop was in late delivery results.")
    for fine in ("Rio de Janeiro pulled the overall score down the most.", "ES fell most.", "The score fell most in the last week.",
                 "Late delivery results fell most."):
        assert look(fine) == "", fine
    result = AnalysisResult.model_validate(answer(findings=[finding([(-0.51, "t1")], "Rio fell most.").model_dump()]))
    assert [i.kind for i in fit_issues(result, split, shop[1])] == ["wrong_ranking"]
    for number, flagged in ((0, True), (1, False)):      # a cause Claude added is a claim, a planned one is a guess
        cause_named = answer(causes=[CauseVerdict(number=number, cause="Rio's scores fell most", verdict="minor", reason="r").model_dump()])
        assert bool(fit_issues(AnalysisResult.model_validate(cause_named), split, shop[1])) is flagged
    draft = ReportDraft(title="Scores fell", key_takeaways=["Rio's own score fell most."], executive_summary="Scores fell.", recommendations=[])
    assert any("ES fell most" in p for p in check_draft(draft, [], look))
    assert not any("ES fell most" in p for p in check_draft(draft, []))


def test_a_chart_title_that_ranks_wrongly_gets_the_plain_title(shop, monkeypatch):
    split = run(shop, "breakdown_by", **SCORE, dimension="customers.state")
    worst = min(split.rows, key=lambda x: x["change"])["segment"]
    other = next(x["segment"] for x in split.rows if x["segment"] != worst)
    split.rows = [{**x, "change": x["change"] - (0.5 if x["segment"] == worst else 0)} for x in split.rows]
    spec = lambda who: ChartSpec(finding=1, chart_type="bar", source="t1", x="segment", y=["change"], title=f"{who} fell most")
    monkeypatch.setattr(orchestrator, "analysis_context", lambda state: shop[1])
    for name in ("kpi_cards", "analysed_periods", "asked_metric"):
        monkeypatch.setattr(orchestrator, name, lambda *a, **k: None)
    for who, kept in ((worst, True), (other, False)):
        monkeypatch.setattr(orchestrator.viz_agent, "propose_charts", lambda *a, **k: {1: spec(who)})
        analysis = SimpleNamespace(result=object(), results_by_id={"t1": split}, plan=SimpleNamespace(question_type="diagnostic"))
        state = SimpleNamespace(analysis=analysis, charts={}, logger=None, db_path=shop[0])
        orchestrator.propose_charts(state, None)
        assert (state.charts[1].title == f"{who} fell most") is kept


def test_an_event_that_hits_what_is_under_way(tmp_path):
    """Trucks stand still from 21 to 31 May. Orders placed before that arrive late; the ones placed after are promised later."""
    path, begin, stop, go = tmp_path / "strike.duckdb", date(2026, 4, 1), date(2026, 5, 21), date(2026, 6, 1)
    orders = []
    for n in range(100):
        placed = begin + timedelta(days=n)
        arrived = placed + timedelta(days=7)
        arrived = go + timedelta(days=arrived.day % 5) if stop <= arrived < go else arrived
        promised = placed + timedelta(days=30 if stop <= placed < go else 8)
        orders += [(f"O{n}-{i}", placed, promised, arrived if i or n % 9 else promised + timedelta(days=1)) for i in range(10)]
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE orders (order_id VARCHAR, ordered_at DATE, promised DATE, arrived DATE)")
        con.executemany("INSERT INTO orders VALUES (?, ?, ?, ?)", orders)
    keep = {**CONTEXT, "tables": CONTEXT["tables"][:1], "relationships": [], "metrics": [CONTEXT["metrics"][1]],
            "columns": [c for c in CONTEXT["columns"] if c["table"] == "orders" and c["column"] != "customer_id"]}
    context = DatasetContext.model_validate(keep)
    cleaning.rebuild([], path, derived=context.derived)
    may = {"metric": "order_count", "period_a": "2026-04", "period_b": "2026-05"}
    scan = run_tool("find_causes", {**may, "filters": {"delivery_result": "Late"}}, context, path)
    event = next(e for e in scan.summary["unusual_on_other_dates"] if e["date_column"] == "orders.arrived")
    assert (event["from"], event["to"]) == ("2026-05-21", "2026-05-31")
    assert event["rows"] < 0.1 * event["typical"]
    before, hit, later = event["stages"]
    assert hit["share_b_pct"] > 3 * hit["share_a_pct"] and later["share_b_pct"] <= later["share_a_pct"] and event["explained_pct"] == 100
    assert sum(x["value_b"] for x in event["stages"]) == scan.summary["value_b"] and event["rows_in_next_7_days"] > event["typical"]
    shown = finding_tables(finding([(event["rows"], "t1")], "Deliveries stopped."), {"t1": scan}, context)
    assert [t.title for t in shown] == ["Late orders by where they stood on 21 May 2026", "Unusually quiet or busy days"]
    assert shown[0].header[-1] == "Late share May 2026" and [row[0] for row in shown[0].rows] == ["Finished before", "Under way", "Started later"]
    assert "31 May 2026" in [row[2] for row in shown[1].rows]
    assert shown[1].header[3] == "Orders" and "Months by" not in shown[1].note
    assert scan.summary["share_of_all_b_pct"] > 2 * scan.summary["share_of_all_a_pct"]
    with duckdb.connect(str(path), read_only=True) as con:
        assert "Counted by arrived, 21 May 2026 to 31 May 2026 had unusually few orders" in " ".join(fact_lines(change_facts(con, context, **may), context))

    # Placed after 21 May is not where the strike shows, so that alone can't rule it out.
    plan = AnalysisPlan.model_validate({**WHY, "possible_causes": [cause("Truckers went on strike.", columns=["orders.ordered_at", "orders.arrived"])]})
    ask = lambda column: run_tool("run_sql", {"title": "Late orders", "sql": (
        f"SELECT COUNT(*) AS late_orders FROM orders WHERE delivery_result = 'Late' AND {column} >= DATE '2026-05-21'")}, context, path)
    queries = {"t2": ask("ordered_at"), "t3": ask("arrived")}
    strike = lambda **v: AnalysisResult.model_validate(answer(causes=[CauseVerdict(number=1, cause="Strike", reason="r", **v).model_dump()]))
    for evidence, stands in (("t2", False), ("t3", True)):
        result = strike(verdict="ruled_out", evidence=[evidence])
        assert any("already under way" in p for p in cause_problems(result, plan, queries, context)) is not stands
        settle_verdicts(result, plan, queries, context)
        assert result.causes[0].verdict == ("ruled_out" if stands else "not_measured")

    # What arrived during the strike can't rule it out either, once the scan has tested it: the held-up orders arrive later.
    results = {"t1": scan, **queries}
    result = strike(verdict="ruled_out", evidence=["t3"])
    assert "Of the orders under way on 21 May 2026" in cause_problems(result, plan, results, context)[0]
    settle_verdicts(result, plan, results, context)
    assert result.causes[0].verdict == "not_measured"
    named = strike(verdict="supported", evidence=["t1"], group="under_way")
    assert not cause_problems(named, plan, results, context)
    settle_verdicts(named, plan, results, context)
    assert (named.causes[0].verdict, named.causes[0].explains_pct, named.causes[0].measured_on) == ("supported", 100, "under way on 21 May 2026")

    # An event behind most of the change is never left out: Claude hears of it once, then code writes the note.
    missed, note = missed_event(named, plan, results)
    assert "no finding mentions" in missed and note.startswith("Not covered by the findings. Counted by arrived, there were only")
    named.findings = [finding([(event["rows"], "t1")], "Deliveries stopped.", "likely")]
    assert missed_event(named, plan, results) == ("", "")


def test_not_in_the_data_is_looked_up():
    context = DatasetContext.model_validate(CONTEXT)
    assert "orders.delivery_result" in missing_problem("Delivery results by courier are not in the data.", context)
    assert "a table 'payments'" in missing_problem("The cause is open; the data lacks carrier and payment detail.", context)
    for fine in ("The data has no carrier information.", "The data has no payment dispatch records.", "There is no customer data on income.", "Why the delivery result got worse is not in the data.", "Late orders rose."):
        assert missing_problem(fine, context) == "", fine


def test_the_same_measure_always_gets_the_same_verdict():
    assert [fair_verdict("not_measured", s) for s in (4, 18, 32, 78)] == ["ruled_out", "minor", "not_measured", "not_measured"]
    assert {fair_verdict(v, 18) for v in ("supported", "minor", "ruled_out", "not_measured")} == {"minor"}
    assert fair_verdict("supported", 44, by_size=True) == "ruled_out"       # 68% of the rows, 44% of the change
