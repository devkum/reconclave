"""
core/headers.py: column headers a manager can read. No AI here.

A custom query names its columns for the database (accounts_paid_oct_not_paid_nov).
A table in a report needs headers for people ("Accounts"). So Claude writes a header
for each column next to its query, and this file checks them:

  tidy_header()      fixes simple slips itself: "failed nov invoice" -> "Failed Nov invoice",
                     "refund_amt" -> "Refund amount"
  header_problems()  what code can't fix: too long, code words such as "cnt"
  clean_headers()    the headers for a whole result, or a message that sends them back to Claude
  column_header()    the header to show for one column of a result, used by every table and chart

Analogy: renaming the columns of a raw export before pasting it into a board paper.
"""

import re

from core.naming import label

MAX_WORDS, MAX_CHARS = 5, 32
TITLE_WORDS = 16   # a table title, which carries what the headers share

# Shorthand with one clear meaning: code writes it out.
FULL_WORDS = {"pct": "%", "perc": "%", "qty": "quantity", "amt": "amount", "acct": "account", "accts": "accounts",
              "cust": "customer", "custs": "customers", "txn": "transaction", "txns": "transactions",
              "prev": "previous", "yr": "year"}
# Shorthand with no clear meaning, or none at all for a reader: Claude has to choose the words.
CODE_WORDS = {"cnt", "ct", "num", "nbr", "val", "tot", "curr", "cur", "seg", "cat", "desc", "grp", "agg", "tmp",
              "col", "res", "flg", "ind", "dt", "mth", "wk", "inv", "invs", "subs", "diff", "n", "x"}


def tidy_header(text: str) -> str:
    """A header with simple slips fixed: underscores, shorthand, months and the first letter."""
    parts = [FULL_WORDS.get(p.lower(), p) for p in str(text).replace("_", " ").split()]
    text = " ".join(parts)
    if header_problems(text):   # a unit in brackets at the end is the first thing to go when space is short
        text = re.sub(r"\s*\([^()]*\)$", "", text) or text
    return label(text, keep_case=True)


def header_problems(header: str) -> list[str]:
    """Why a header isn't ready for a report, one short reason per problem. Empty means it is fine."""
    problems = []
    if len(header.split()) > MAX_WORDS or len(header) > MAX_CHARS:
        problems.append(f"too long (at most {MAX_WORDS} words and {MAX_CHARS} characters)")
    codes = [w for w in re.findall(r"[A-Za-z]+", header) if w.lower() in CODE_WORDS]
    if codes:
        problems.append(f"'{codes[0]}' is a code word, write it out")
    return problems


def clean_headers(columns: list[str], given: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """
    ({column: header}, problems) for a query result. Columns without a header from Claude use their own
    name, tidied, so a query whose names already read well needs nothing extra.
    """
    by_name = {k.lower(): v for k, v in given.items() if v and v.strip()}
    headers = {c: tidy_header(by_name.get(c.lower(), c)) for c in columns}
    problems = [f"{c}: '{h}' is {reason}" if reason.startswith("too") else f"{c}: {reason}"
                for c, h in headers.items() for reason in header_problems(h)]
    shown = list(headers.values())
    problems += [f"'{h}' is used for more than one column" for h in dict.fromkeys(shown) if shown.count(h) > 1]
    return headers, problems


FRACTION_WORDS = re.compile(r"(^|_)(share|rate|fraction)(_|$)", re.IGNORECASE)


def is_fraction(result, column: str) -> bool:
    """True for a share that a query of Claude's kept as part of one (late_share = 0.18), which reads as 18%."""
    if result.tool != "run_sql" or not FRACTION_WORDS.search(column) or re.search(r"pct|percent|per_", column, re.IGNORECASE):
        return False
    values = [r.get(column) for r in result.rows if isinstance(r.get(column), (int, float)) and not isinstance(r.get(column), bool)]
    return bool(values) and all(0 <= v <= 1 for v in values) and any(0 < v < 1 for v in values)


def column_header(result, column: str) -> str:
    """The header to show for a column of a tool result: the checked one, or the column name in words."""
    return (result.args.get("headers") or {}).get(column) or label(column)
