"""
Tests for core/unique_counts.py: a total may not count an account twice.

The data is the case from a real run, made small. October has 6 accounts with 7 invoice
rows, because A1's paid invoice was refunded and the refund is a row of its own:
  paid A1 A2 A3 A4, failed A5 A6, refunded A1  ->  4 + 2 + 1 = 7, but 6 different accounts
"""

import duckdb
import pytest

from agents.analytics_agent import SUBMIT, run_analysis
from agents.review_agent import SUBMIT as SUBMIT_REVIEW, question_finding
from core.unique_counts import counted_noun, id_columns, limit_confidence, unique_count_issues
from schemas.analysis import AnalysisResult
from schemas.context import DatasetContext
from tests.fakes import FakeLLM, tool
from tests.test_agent import PLAN
from tools.registry import run_tool

MODEL = "claude-haiku-5-5"
ROWS = [("I1", "A1", "EMEA", "paid", "2026-10-01"), ("I2", "A2", "EMEA", "paid", "2026-10-01"),
        ("I3", "A3", "APAC", "paid", "2026-10-01"), ("I4", "A4", None, "paid", "2026-10-01"),
        ("I5", "A5", "EMEA", "failed", "2026-10-01"), ("I6", "A6", "APAC", "failed", "2026-10-01"),
        ("R1", "A1", "EMEA", "refunded", "2026-10-01"), ("I7", "A1", "EMEA", "paid", "2026-11-01")]
METRICS = [("active_accounts", "COUNT(DISTINCT account_id)"), ("invoice_count", "COUNT(*)"), ("mrr", "SUM(100)")]
CONTEXT = DatasetContext.model_validate({
    "domain_summary": "Subscriptions.", "relationships": [], "default_grain": "month", "date_rules": [],
    "tables": [{"table": "invoices", "grain": "one row per invoice", "description": "", "time_column": "month"}],
    "columns": [{"table": "invoices", "column": c, "role": r, "description": ""} for c, r in
                [("invoice_id", "id"), ("account_id", "id"), ("region", "dimension"), ("status", "status"),
                 ("month", "timestamp")]],
    "metrics": [{"name": n, "description": "", "table": "invoices", "expression": e, "filter": None, "unit": "count",
                 "additive": True} for n, e in METRICS]})

BY_STATUS = "SELECT status, {count} AS {name} FROM invoices WHERE month = DATE '2026-10-01' GROUP BY status ORDER BY 1"
DISTINCT = BY_STATUS.format(count="COUNT(DISTINCT account_id)", name="accounts")
LABEL = "Accounts invoiced in October"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "invoices.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE invoices (invoice_id VARCHAR, account_id VARCHAR, region VARCHAR, status VARCHAR, month DATE)")
        con.executemany("INSERT INTO invoices VALUES (?, ?, ?, ?, ?)", [list(r) for r in ROWS])
    return path


def number(label, *parts, value=None) -> dict:
    ref = {"value": sum(parts) if value is None else value, "label": label, "evidence": "t1"}
    if parts:
        ref["calculation"] = {"operation": "sum", "inputs": [{"value": p, "evidence": "t1"} for p in parts]}
    return ref


def submitted(ref, headline="Accounts were invoiced in October.") -> dict:
    return {"answer": "See the finding.", "caveats": [], "not_established": [], "next_questions": [],
            "findings": [{"headline": headline, "detail": "", "numbers": [ref], "confidence": "established"}]}


def check(db, name, args, ref):
    """[(kind, severity)] for one listed number, and the finding's confidence after the limit."""
    done = run_tool(name, args, CONTEXT, db)
    assert not done.error, done.error
    result = AnalysisResult.model_validate(submitted(ref))
    issues = unique_count_issues(result, {"t1": done}, CONTEXT, db)
    limit_confidence(result, issues)
    return [(i.kind, i.severity) for i in issues], result.findings[0].confidence


def sql(text: str) -> tuple[str, dict]:
    return "run_sql", {"sql": text, "title": "October invoices"}


@pytest.mark.parametrize("query", [
    DISTINCT, BY_STATUS.format(count="COUNT(*)", name="accounts"),
    BY_STATUS.format(count="SUM(CASE WHEN month IS NOT NULL THEN 1 ELSE 0 END)", name="accounts")])
def test_groups_that_overlap_are_caught(db, query):
    assert check(db, *sql(query), number(LABEL, 4, 2, 1)) == ([("double_count", "error")], "likely")


def test_rows_called_accounts_are_caught(db):
    whole = "SELECT {} FROM invoices WHERE month = DATE '2026-10-01'"
    assert check(db, *sql(whole.format("COUNT(*) AS accounts")), number(LABEL, value=7))[0] == [("double_count", "error")]
    # The query says invoices and the finding says accounts: also flagged, as a warning because labels are read as words.
    assert check(db, *sql(whole.format("COUNT(*) AS invoices")), number(LABEL, value=7))[0] == [("double_count", "warning")]
    assert check(db, *sql(whole.format("COUNT(DISTINCT account_id) AS accounts")), number(LABEL, value=6)) == ([], "established")
    assert check(db, *sql(whole.format("COUNT(*) AS invoices")), number("Invoices in October", value=7)) == ([], "established")


def test_totals_that_are_safe_pass(db):
    assert check(db, *sql(DISTINCT), number("Accounts paid or failed", 4, 2)) == ([], "established")   # no one is in both
    invoices = BY_STATUS.format(count="COUNT(*)", name="invoices")
    assert check(db, *sql(invoices), number("October invoices of these accounts", 4, 2, 1)) == ([], "established")
    money = BY_STATUS.format(count="SUM(100)", name="mrr")
    assert check(db, *sql(money), number("MRR of accounts in October", 400, 200, 100)) == ([], "established")
    one_group_each = ("WITH a AS (SELECT account_id, MAX(status) AS status FROM invoices WHERE month = DATE '2026-10-01' "
                      "GROUP BY 1) SELECT status, COUNT(*) AS accounts FROM a GROUP BY status")
    assert check(db, *sql(one_group_each), number(LABEL, 3, 2, 1)) == ([], "established")


def test_a_total_code_cannot_recount_is_not_established(db):
    columns = ("SELECT COUNT(DISTINCT account_id) FILTER (WHERE status = 'paid') AS paid_accounts, "
               "COUNT(DISTINCT account_id) FILTER (WHERE status = 'refunded') AS refunded_accounts FROM invoices")
    assert check(db, *sql(columns), number(LABEL, 4, 1)) == ([("unconfirmed_total", "warning")], "likely")
    inside = f"SELECT SUM(accounts) AS accounts FROM ({DISTINCT}) AS g"   # the same mistake, hidden in the SQL
    assert check(db, *sql(inside), number(LABEL, value=7)) == ([("unconfirmed_total", "warning")], "likely")


def test_metric_tools_are_counted_again_too(db):
    months = {"metric": "active_accounts", "start": "2026-10", "end": "2026-11"}
    assert check(db, "trend", months, number("Active accounts", 6, 1))[0] == [("double_count", "error")]   # A1 in both
    regions = {"metric": "active_accounts", "dimension": "region", "period": "2026-10"}
    assert check(db, "top_n", regions, number("Active accounts", 3, 2, 1)) == ([], "established")   # one has no region
    statuses = {**regions, "dimension": "status"}
    assert check(db, "top_n", statuses, number("Active accounts", 4, 2, 1))[0] == [("double_count", "error")]
    assert check(db, "top_n", {**statuses, "metric": "invoice_count"}, number("Invoices", 4, 2, 1)) == ([], "established")


def test_what_a_label_counts():
    ids = id_columns(CONTEXT)
    assert counted_noun("Accounts with a paid October invoice", ids) == "account"
    assert counted_noun("Customers lost", ids) == "account"          # the data calls customers accounts
    assert counted_noun("Account invoices", ids) == "invoice"
    assert counted_noun("Active users", ids) == ""                   # an account can have many users


def test_claude_gets_it_back_and_can_fix_it(db):
    whole = tool("run_sql", {"sql": "SELECT COUNT(DISTINCT account_id) AS accounts FROM invoices WHERE month = "
                                    "DATE '2026-10-01'", "title": "Accounts invoiced"})
    wrong = submitted(number(LABEL, 4, 2, 1), "7 accounts were invoiced in October.")
    right = submitted({"value": 6, "label": LABEL, "evidence": "t2"}, "6 accounts were invoiced in October.")
    first = [tool("run_sql", {"sql": DISTINCT, "title": "Accounts by status"})]
    llm = FakeLLM(turns=[first, [tool(SUBMIT, wrong)], [whole], [tool(SUBMIT, right)]])
    run = run_analysis("How many?", PLAN, CONTEXT, llm, MODEL, db)
    feedback = llm.chat_requests[2]["messages"][-1]["content"][0]["content"]
    assert "not the number of different accounts: that is 6" in feedback and "COUNT(DISTINCT id)" in feedback
    assert run.provenance == [] and run.result.findings[0].confidence == "established"

    # Claude insists: the reviewer sees it, and the finding is no longer established.
    llm = FakeLLM(turns=[first, [tool(SUBMIT, wrong)], [tool(SUBMIT, wrong)]])
    run = run_analysis("How many?", PLAN, CONTEXT, llm, MODEL, db)
    assert [i.kind for i in run.provenance] == ["double_count"] and run.result.findings[0].confidence == "likely"
    assert "lowered the confidence" in run.provenance[0].problem and "include something twice" in run.message

    # "Question this" can't bring the mistake back in through a correction.
    fix = {"verdict": "wrong", "explanation": "The wording was unclear.",
           "corrected_finding": {**wrong["findings"][0], "headline": "7 accounts got an October invoice."}}
    review = question_finding(run, 1, "Is it 7?", CONTEXT, FakeLLM(turns=[[tool(SUBMIT_REVIEW, fix)]] * 2), MODEL, db)
    assert review.status == "blocked" and "includes something twice" in review.message
