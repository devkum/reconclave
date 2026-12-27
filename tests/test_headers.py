"""
Tests for table headers and one-row results: a table in a report must read like a person made it.

The case is a real slide. Its headers were "Accounts paid oct not paid nov", "With failed nov invoice",
"With refunded nov only" and "With no nov invoice", over one wide row: 202, 5, 0, 197.
"""

import pytest

from core.headers import clean_headers, header_problems, tidy_header
from core.naming import label, words
from dashboard.tables import list_table, tables_html
from tests.test_unique_counts import CONTEXT, db  # noqa: F401 (db is a fixture)
from tools.registry import run_tool

ROW = {"accounts_paid_oct_not_paid_nov": 202, "with_failed_nov_invoice": 5, "with_refunded_nov_only": 0,
       "with_no_nov_invoice": 197}
TITLE = "EMEA Starter accounts that paid in October but not in November"
HEADERS = {"accounts_paid_oct_not_paid_nov": "Accounts", "with_failed_nov_invoice": "Failed invoice",
           "with_refunded_nov_only": "Refunded invoice", "with_no_nov_invoice": "No invoice"}


def one_row(db, row: dict, **extra):  # noqa: F811
    sql = "SELECT " + ", ".join(f"{v} AS {k}" for k, v in row.items()) + " FROM invoices LIMIT 1"
    return run_tool("run_sql", {"sql": sql, "title": TITLE, **extra}, CONTEXT, db)


def test_months_get_a_capital_and_everyday_words_do_not():
    assert label("paid_in_nov") == "Paid in Nov" and words("oct_mrr") == "Oct MRR"
    assert label("orders_may") == "Orders May" and label("may_2026_orders") == "May 2026 orders"
    assert label("customers_who_may_leave") == "Customers who may leave"


def test_simple_slips_are_fixed_and_code_words_are_not_guessed():
    assert tidy_header("refund_amt") == "Refund amount" and tidy_header("failed nov invoice") == "Failed Nov invoice"
    assert tidy_header("Paid in Pune") == "Paid in Pune"
    assert header_problems("No November invoice") == []
    assert header_problems("Order cnt") and header_problems("Accounts paid Oct not paid Nov")
    assert clean_headers(["a_1", "b_1"], {"a_1": "Accounts", "b_1": "Accounts"})[1]


def test_unreadable_headers_go_back_with_what_to_do(db):  # noqa: F811
    r = one_row(db, ROW)
    assert "accounts_paid_oct_not_paid_nov" in r.error and "`headers`" in r.error
    assert "the title has" in one_row(db, {"accounts": 5}, title="one two three " * 6).error


def test_a_total_and_its_parts_read_as_a_table_with_shares(db):  # noqa: F811
    r = one_row(db, ROW, headers=HEADERS, line_label="November invoice", value_label="Accounts",
                total_column="accounts_paid_oct_not_paid_nov")
    t = list_table("t3", r, None)
    assert t.title == TITLE and t.header == ["November invoice", "Accounts", "Share"]
    assert t.rows == [["No invoice", "197", "98%"], ["Failed invoice", "5", "2%"], ["Total", "202", "100%"]]
    assert TITLE in tables_html([t])
    assert list_table("t3", one_row(db, ROW, headers=HEADERS), None).rows == t.rows   # total not named by Claude


@pytest.mark.parametrize("row, total", [
    ({"october_accounts": 100, "november_accounts": 80, "lost_accounts": 20}, ""),   # adds up, but not parts
    ({"october_mrr": 100, "kept_mrr": 80, "change_in_mrr": 20}, ""),
    ({"customers": 5, "orders": 3, "returned": 2}, ""),                              # small numbers add up by chance
    ({"accounts": 100, "paid": 80, "failed": 30}, "accounts")])                      # Claude said so, but they don't
def test_no_shares_unless_the_columns_are_parts_of_the_total(db, row, total):  # noqa: F811
    r = one_row(db, row, total_column=total)
    t = list_table("t1", r, None)
    assert t.header == ["Measure", "Value"] and len(t.rows) == 3
    assert bool(r.note) == bool(total)
