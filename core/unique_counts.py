"""
core/unique_counts.py: make sure an account is not counted twice. No AI here.

core/provenance.py proves that 202 = 197 + 3 + 2 and that each part is in the query result. That
is not enough: two accounts had a paid invoice AND a refund, so they sit in two of the groups, and
only 200 different accounts exist. Counts of people or things can only be added up when no one is
in two groups.

So for every count of accounts, customers, orders and so on, code asks the data again:

  - an added-up count: the same query without the split, counting each id once
  - a count of rows that is called accounts (COUNT(*) AS accounts): the same query, counting ids

There are three outcomes. The counts agree: nothing is said. They differ: "double_count". Code can't
redo the count (the groups come from different queries, for example): "unconfirmed_total". Both go
back to Claude once. A finding that still has either can't be "established" (limit_confidence).

What this does not catch: a query that counts each account once but picks the wrong accounts.

Analogy: adding up monthly active users to get a yearly figure. Anyone active in two months is
counted twice, so you go back to the user list and count the names.
"""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import duckdb
import sqlglot
from sqlglot import exp

from core import database
from core.provenance import best_place, close_enough, is_plain_number, show, trace_all
from schemas.analysis import CALCULATED, AnalysisResult, NumberRef, ProvenanceIssue
from schemas.context import ColumnInfo, DatasetContext
from tools.base import (
    ToolError, ToolResult, filters_where, get_dimension, get_metric, metric_base_sql, parse_filters, parse_period, q,
    resolve_table, run_query, time_column,
)
from tools.generic import BLANK

KINDS = ("double_count", "unconfirmed_total")
CAPPED = (*KINDS, "parts_mismatch", "mixed_dates", "unexplained", "wrong_ranking")   # a finding with one of these can't be established
# Different words for the same thing: "customers" may well be what the data calls account_id. Users are
# left out, because one account can have many.
PEOPLE = {"account", "customer", "client", "subscriber", "buyer", "shopper"}
NAMED_AS_ID = re.compile(r"(^|_)(id|key|code|uuid)$|[a-z]I[dD]$|^(id|uuid)$")
UNIQUE_SHARE = 0.95   # a few repeated rows are a data problem, not a sign that the column means something else
# A label with one of these is about an amount or a rate, not about how many there are.
NOT_A_COUNT = re.compile(r"%|\b(mrr|arr|revenue|amount|value|cost|price|spend|sales total|currency|share|rate|ratio|"
                         r"percent|percentage|pct|average|avg|mean|median|per|days|hours|score)\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# What is being counted
# ---------------------------------------------------------------------------

def noun_of(id_column: str) -> str:
    """account_id -> account, customer_unique_id -> customer, payment_method_id -> payment method."""
    return re.sub(r"(_unique)?_(id|key|code|uuid|number)$", "", id_column.lower()).replace("_", " ")


def plural(noun: str) -> str:
    return noun[:-1] + "ies" if re.search(r"[^aeiou]y$", noun) else noun + "s"


def identifies(con, context: DatasetContext, info: ColumnInfo) -> bool:
    """
    Can this column tell one thing from another? account_id can, also where it repeats (one account, many invoices). A
    number that is used again can't: flight 1545 leaves every day, so 1,261 cancelled flights have only 824 flight
    numbers. A name ending in id, key, code or uuid is trusted. Any other has to be linked to by another table, or hardly
    ever repeat in a table that has it.
    """
    if NAMED_AS_ID.search(info.column):
        return True
    if any(info.column in (r.from_column, r.to_column) and info.table in (r.from_table, r.to_table) for r in context.relationships):
        return True
    for c in context.columns_with_role("id"):
        if con is None or c.column != info.column:
            continue
        try:
            filled, different = con.execute(f"SELECT COUNT({q(c.column)}), COUNT(DISTINCT {q(c.column)}) FROM "
                                            f"{resolve_table(con, c.table)}").fetchone()
        except (duckdb.Error, ToolError):
            continue
        if filled and different >= UNIQUE_SHARE * filled:
            return True
    return False


def id_columns(context: DatasetContext, con=None) -> dict[str, list[str]]:
    """{"account": ["account_id"], "invoice": ["invoice_id"]} from the approved semantic layer: the ids that can be trusted."""
    found: dict[str, list[str]] = {}
    for c in context.columns_with_role("id"):
        if not identifies(con, context, c):
            continue
        names = found.setdefault(noun_of(c.column), [])
        if c.column not in names:
            names.append(c.column)
    return found


def counted_noun(text: str, ids: dict[str, list[str]]) -> str:
    """
    The thing a label or a column name counts: "Accounts with a paid invoice" -> account. The first one
    named counts, but in "customer orders" the last word of the pair does. '' if it names none.
    """
    text = re.sub(r"[_\s]+", " ", text.lower())
    words = {form: noun for noun in ids for form in (noun, plural(noun))}
    people = [n for n in ids if n in PEOPLE]
    if len(people) == 1:
        words |= {form: people[0] for p in PEOPLE - set(ids) for form in (p, plural(p))}
    if not words:
        return ""
    pattern = "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))
    first = re.search(rf"\b(?:{pattern})\b(?:\s+(?:{pattern})\b)*", text)
    return words[re.findall(rf"\b(?:{pattern})\b", first.group(0))[-1]] if first else ""


def count_node(expression: exp.Expression) -> exp.Expression | None:
    """
    The COUNT inside a column, or None if the column is anything else (a sum of money, an average, a
    ratio). SUM(CASE WHEN ... THEN 1 ELSE 0 END) is a count too.
    """
    inside = list(expression.find_all(exp.AggFunc))
    if len(inside) != 1 or expression.find(exp.Window, exp.Subquery, exp.Select):
        return None
    node = parent = inside[0]
    while parent is not expression:   # only wrappers that keep it a count, e.g. a FILTER or a CAST
        parent = parent.parent
        if not isinstance(parent, (exp.Filter, exp.Cast, exp.Paren, exp.Coalesce, exp.Round)):
            return None
    if isinstance(node, (exp.Count, exp.CountIf)):
        return node
    if isinstance(node, exp.Sum) and isinstance(node.this, exp.Case):
        results = [i.args["true"] for i in node.this.args["ifs"]] + [node.this.args.get("default")]
        if all(r is None or r.sql() in ("0", "1", "NULL") for r in results):
            return node
    return None


def distinct_part(node: exp.Expression) -> exp.Distinct | None:
    return node.this if isinstance(node, exp.Count) and isinstance(node.this, exp.Distinct) else None


def count_ids(expression: exp.Expression, id_sql: str) -> exp.Expression:
    """The same column, counting each id once: COUNT(*) FILTER (x) -> COUNT(DISTINCT account_id) FILTER (x)."""
    new = expression.copy()
    node = count_node(new)
    inner = node.this
    if isinstance(node, exp.CountIf):
        what = f"CASE WHEN {inner.sql('duckdb')} THEN {id_sql} END"
    elif isinstance(node, exp.Sum):
        what = f"CASE WHEN ({inner.sql('duckdb')}) = 1 THEN {id_sql} END"
    elif isinstance(inner, exp.Star) or isinstance(inner, exp.Literal):
        what = id_sql
    else:   # COUNT(column) or COUNT(DISTINCT column): only rows where that column is filled in
        column = inner.expressions[0] if isinstance(inner, exp.Distinct) else inner
        what = f"CASE WHEN ({column.sql('duckdb')}) IS NOT NULL THEN {id_sql} END"
    replacement = sqlglot.parse_one(f"COUNT(DISTINCT {what})", read="duckdb")
    if node is new:
        return replacement
    node.replace(replacement)
    return new


# ---------------------------------------------------------------------------
# Counting again: each reader returns the number of different ids, or None when it can't tell
# ---------------------------------------------------------------------------

@dataclass
class Claim:
    """One count to check: the rows of one result column that a listed number is made of."""

    result: ToolResult
    column: str
    rows: list[dict]
    total: float        # what the rows add up to


@dataclass
class Recount:
    noun: str = ""              # what is counted; '' means this is not a count of things
    unique: float | None = None # how many different ones there are; None = could not be worked out
    sure: bool = True           # False when the label and the column name different things
    added_in_sql: bool = False  # the query itself adds up counts: SUM(accounts) over a list of groups


def one_value(con, sql: str) -> float | None:
    try:
        _, rows, _ = run_query(con, sql)
    except ToolError:
        return None
    value = next(iter(rows[0].values())) if rows else None
    return float(value) if is_plain_number(value) else None


def row_condition(keys: dict[str, exp.Expression], record: dict) -> str:
    """The condition that picks the rows behind one group, e.g. status = 'paid'."""
    parts = []
    for name, key in keys.items():
        sql, value = f"({key.sql('duckdb')})", record[name]
        if value is None:
            parts.append(f"{sql} IS NULL")
        elif is_plain_number(value):
            parts.append(f"ABS({sql} - {value}) < 0.0001")
        else:
            text = re.sub(r"^(\d{4}-\d\d-\d\d)T", r"\1 ", str(value)).replace("'", "''")   # a time, as DuckDB writes it
            parts.append(f"CAST({sql} AS VARCHAR) = '{'true' if value is True else 'false' if value is False else text}'")
    return "(" + " AND ".join(parts or ["TRUE"]) + ")"


def group_keys(select: exp.Select, columns: dict[str, exp.Expression]) -> dict[str, exp.Expression] | None:
    """{output column: expression} for a query's GROUP BY. None if a group can't be recognised from its row."""
    group = select.args.get("group")
    if group is None:
        return {}
    if any(group.args.get(k) for k in ("rollup", "cube", "grouping_sets")):
        return None
    if group.args.get("all"):
        return {n: e for n, e in columns.items() if not e.find(exp.AggFunc)}
    names, keys = list(columns), {}
    for item in group.expressions:
        if isinstance(item, exp.Literal) and item.is_int and 1 <= int(item.this) <= len(names):
            name = names[int(item.this) - 1]
        else:
            name = next((n for n, e in columns.items() if e == item), None) or \
                   next((n for n in names if isinstance(item, exp.Column) and not item.table and n == item.name.lower()), None)
        if name is None:
            return None
        keys[name] = columns[name]
    return keys


def adds_up_counts(select: exp.Expression, expression: exp.Expression | None) -> bool:
    """SUM(accounts) where accounts is a COUNT made deeper in the same query."""
    total = expression.find(exp.Sum) if expression is not None else None
    if total is None or not isinstance(total.this, exp.Column):
        return False
    return any(e.alias_or_name.lower() == total.this.name.lower() and count_node(e.unalias()) is not None
               for inner in select.find_all(exp.Select) if inner is not select for e in inner.expressions)


def recount_query(con, claim: Claim, label: str, ids: dict[str, list[str]]) -> Recount:
    """For run_sql: Claude's own query again, for the same groups, without the split and counting ids."""
    try:
        select = sqlglot.parse_one(claim.result.sql[0], read="duckdb")
    except (sqlglot.errors.ParseError, IndexError):
        return Recount()
    named = {} if not isinstance(select, exp.Select) else {
        e.alias_or_name.lower(): e.unalias() for e in select.expressions}
    expression = named.get(claim.column.lower())
    in_label, in_column = counted_noun(label, ids), counted_noun(claim.column, ids)
    if expression is None or (node := count_node(expression)) is None:
        # Not a plain count at this level. If the column is named after a thing it may add up counts
        # made deeper in the query, so an added-up total can't be confirmed. Money and rates are fine.
        deeper = expression is None or not expression.find(exp.AggFunc) or select.find(exp.CTE, exp.Subquery)
        whole = all(float(r[claim.column]).is_integer() for r in claim.rows)
        if not deeper or not whole or NOT_A_COUNT.search(claim.column.replace("_", " ")):
            return Recount()
        nested = adds_up_counts(select, expression)
        return Recount(in_column or (in_label if nested else ""), added_in_sql=nested)

    distinct = distinct_part(node)
    own = ""
    if distinct is not None:
        column = next((c.name.lower() for c in distinct.find_all(exp.Column)
                       if any(c.name.lower() in (n.lower() for n in names) for names in ids.values())), "")
        column = column or next((c.name.lower() for c in distinct.find_all(exp.Column)), "")
        own = noun_of(column)
    noun = in_label or own or in_column
    if not noun:
        return Recount()
    counted_as = own or in_column
    sure = not counted_as or counted_as == noun
    if distinct is not None and noun == own and len(claim.rows) == 1:
        return Recount(noun, claim.total)   # one group, each id once: right by definition

    keys = group_keys(select, named)
    if keys is None or select.args.get("distinct") or not all(k in {c.lower() for c in claim.rows[0]} for k in keys):
        return Recount(noun, sure=sure)
    records = [{k.lower(): v for k, v in r.items()} for r in claim.rows]
    chosen = " OR ".join(dict.fromkeys(row_condition(keys, r) for r in records))

    def ask(column: exp.Expression, grouped: bool) -> str:
        new = select.copy()
        for part in ("group", "having", "order", "limit", "offset", "qualify"):
            new.set(part, None)
        new = new.select(exp.alias_(column.copy(), "recounted_total"), append=False).where(chosen, dialect="duckdb")
        if grouped and keys:
            new = new.group_by(*(k.copy() for k in keys.values()))
        return new.sql("duckdb")

    # First prove that these really are the rows behind the number: the original column must add up to it.
    try:
        _, again, _ = run_query(con, ask(expression, grouped=True))
    except ToolError:
        return Recount(noun, sure=sure)
    if abs(sum(r["recounted_total"] or 0 for r in again) - claim.total) > 0.5:
        return Recount(noun, sure=sure)

    if distinct is not None and noun == own:
        return Recount(noun, one_value(con, ask(expression, grouped=False)))
    sources = [s.this.alias_or_name for s in
               [select.args.get("from_") or select.args.get("from"), *(select.args.get("joins") or [])] if s is not None]
    for column in ids.get(noun, []):
        for id_sql in [q(column), *(f"{q(s)}.{q(column)}" for s in sources if s)]:
            unique = one_value(con, ask(count_ids(expression, id_sql), grouped=False))
            if unique is not None:
                return Recount(noun, unique, sure)
    # The id isn't available here. The column then counts what it says it counts, as far as code can tell.
    return Recount(noun if own or in_column == noun else "", sure=sure)


def claim_periods(claim: Claim) -> list[tuple[date, date]]:
    """The dates behind each row of a metric tool's result, end not included."""
    args = claim.result.args
    if claim.result.tool == "trend":
        first, last = parse_period(args["start"])[0], parse_period(args["end"])[1]
        spans = []
        for r in claim.rows:
            start = date.fromisoformat(str(r["period"])[:10])
            end = {"day": start + timedelta(days=1), "week": start + timedelta(days=7)}.get(
                args["grain"], date(start.year + start.month // 12, start.month % 12 + 1, 1))
            spans.append((max(start, first), min(end, last)))
        return spans
    if claim.column in ("value_a", "value_b"):
        return [parse_period(args["period_" + claim.column[-1]])[:2]]
    return [parse_period(r["period"] if claim.result.tool == "compare_periods" else args["period"])[:2] for r in claim.rows]


def recount_metric(con, context: DatasetContext, claim: Claim, label: str, ids: dict[str, list[str]]) -> Recount:
    """For the tools that work on an approved metric: the metric again over all the groups at once, counting ids."""
    args = claim.result.args
    metric = get_metric(context, args["metric"])
    expression = sqlglot.parse_one(metric.expression, read="duckdb")
    node = count_node(expression)
    if node is None:
        return Recount()
    distinct = distinct_part(node)
    own = noun_of(next((c.name for c in distinct.find_all(exp.Column)), "")) if distinct is not None else ""
    in_label, in_metric = counted_noun(label, ids), counted_noun(metric.name, ids)
    noun = in_label or own or in_metric
    if not noun or (len(claim.rows) == 1 and noun == own):
        return Recount(noun, claim.total)
    if noun != own:
        in_table = {c.column for c in context.columns if c.table == metric.table}
        column = next((c for c in ids.get(noun, []) if c in in_table), None)
        if column is None:   # the metric's table doesn't know this id, so its own definition stands
            return Recount()
        expression = count_ids(expression, q(column))

    dimension = get_dimension(context, args["dimension"]) if args.get("dimension") else None
    filters = parse_filters(context, args.get("filters"))
    base, _ = metric_base_sql(con, context, metric, dimension, filters)
    when = q(time_column(context, metric))
    where = "(" + " OR ".join(f"({when} >= DATE '{a}' AND {when} < DATE '{b}')" for a, b in claim_periods(claim)) + ")"
    if metric.filter:
        where += f" AND ({metric.filter})"
    where += filters_where(filters)
    if dimension is not None:
        where += " AND (" + " OR ".join(
            "segment IS NULL" if r["segment"] == BLANK else
            "CAST(segment AS VARCHAR) = '" + str(r["segment"]).replace("'", "''") + "'" for r in claim.rows) + ")"
    unique = one_value(con, f"{base} SELECT {expression.sql('duckdb')} AS recounted_total FROM base WHERE {where}")
    return Recount(noun, unique, sure=(own or in_metric or noun) == noun)


METRIC_COLUMNS = {"compare_periods": ("value", "value_a", "value_b"), "breakdown_by": ("value_a", "value_b"),
                  "top_n": ("value",), "trend": ("value",)}


def recount(con, context: DatasetContext, claim: Claim, label: str, ids: dict[str, list[str]]) -> Recount:
    tool = claim.result.tool
    try:
        if tool == "run_sql":
            return recount_query(con, claim, label, ids)
        if claim.column in METRIC_COLUMNS.get(tool, ()):
            return recount_metric(con, context, claim, label, ids)
        if tool == "active_users" and len(claim.rows) > 1:   # someone active in two months is in both
            return Recount(noun_of(claim.result.args["entity_column"]))
    except (ToolError, AttributeError, KeyError, TypeError, ValueError, sqlglot.errors.SqlglotError):
        return Recount(counted_noun(label, ids))
    return Recount()


# ---------------------------------------------------------------------------
# Finding the rows behind a listed number
# ---------------------------------------------------------------------------

def rows_for_inputs(values: list[float], result: ToolResult, label: str, ids: dict[str, list[str]]) -> Claim | None:
    """The column in which every input has a row of its own. None if there is none, or more than one way to choose."""
    options = []
    for column in result.columns:
        rows, used, clear = [], set(), True
        for v in values:
            found = [i for i, r in enumerate(result.rows) if i not in used and is_plain_number(r.get(column))
                     and close_enough(v, r[column])]
            if not found:
                break
            clear = clear and (len(found) == 1 or len(values) == len(result.rows))
            used.add(found[0])
            rows.append(result.rows[found[0]])
        if len(rows) == len(values) and clear:
            options.append(Claim(result, column, rows, sum(float(r[column]) for r in rows)))
    noun = counted_noun(label, ids)
    return max(options, key=lambda c: bool(noun) and counted_noun(c.column, ids) == noun, default=None)


def check_number(con, context: DatasetContext, ref: NumberRef, results: dict[str, ToolResult],
                 ids: dict[str, list[str]]) -> tuple[str, str, str]:
    """(kind, severity, problem) for one number that already traced, or ('', '', '') when there is nothing to say."""
    ok = ("", "", "")
    added = ref.calculation is not None
    if added and ref.calculation.operation != "sum":
        return ok
    if added:
        sources = {i.evidence for i in ref.calculation.inputs}
        source = results.get(next(iter(sources))) if len(sources) == 1 and CALCULATED not in sources else None
        claim = rows_for_inputs([i.value for i in ref.calculation.inputs], source, ref.label, ids) if source else None
        if claim is not None:
            found = recount(con, context, claim, ref.label, ids)
        else:   # parts from different queries or columns: only a query over all of them can settle it
            whole = all(float(i.value).is_integer() for i in ref.calculation.inputs)
            found = Recount(counted_noun(ref.label, ids) if whole and not NOT_A_COUNT.search(ref.label) else "")
    else:
        source = results.get(ref.evidence)
        place = best_place(ref, source) if source is not None else None
        if place is None or not float(place[1]).is_integer() or NOT_A_COUNT.search(ref.label):
            return ok
        column, value, record = place
        claim = Claim(source, column, [record], value)
        found = recount(con, context, claim, ref.label, ids)
        if found.unique is None and not found.added_in_sql:
            return ok   # nothing was added up, so there is no reason to doubt it

    if not found.noun:
        return ok
    things = plural(found.noun)
    name = f"{show(ref.value)} ('{ref.label}')"
    if found.unique is None:
        return ("unconfirmed_total", "warning",
                f"{name} adds up counts of {things}. Code could not confirm that no {found.noun} is in more than one of "
                f"the groups, so the real total may be lower.")
    if abs(found.unique - claim.total) < 0.5:
        return ok
    why = "The groups overlap" if added else "The query counts rows"
    return ("double_count", "error" if found.sure else "warning",
            f"{name} is not the number of different {things}: that is {show(found.unique)}. {why}, so some {things} "
            f"are counted more than once.")


def unique_count_issues(result: AnalysisResult, results: dict[str, ToolResult], context: DatasetContext,
                        db_path: Path | None) -> list[ProvenanceIssue]:
    """Counts in the findings, the answer and the data notes that may count something twice."""
    issues = []
    with database.get_reader(db_path) as con:
        ids = id_columns(context, con)
        for n, numbers in [*enumerate((f.numbers for f in result.findings), start=1), (0, result.other_numbers)]:
            for ref, t in zip(numbers, trace_all(numbers, results)):
                kind, severity, problem = check_number(con, context, ref, results, ids) if t.ok else ("", "", "")
                if kind:
                    issues.append(ProvenanceIssue(finding=n, value=ref.value, evidence=ref.evidence, kind=kind,
                                                  severity=severity, problem=problem))
    return issues


def limit_confidence(result: AnalysisResult, issues: list[ProvenanceIssue]) -> list[int]:
    """
    A finding whose total did not pass, or whose pieces don't fit together, can't be "established": it becomes "likely". Changes the
    findings in place, says so in the issue the reviewer reads, and returns the finding numbers changed.
    """
    lowered = []
    for i in issues:
        if i.kind in CAPPED and i.finding and result.findings[i.finding - 1].confidence == "established":
            result.findings[i.finding - 1].confidence = "likely"
            lowered.append(i.finding)
    for i in issues:
        if i.kind in CAPPED and i.finding in lowered:
            i.problem += " Code lowered the confidence from Established to Likely."
    return lowered
