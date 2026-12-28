"""
core/consistency.py: do the pieces of an analysis fit together? No AI here.

core/provenance.py proves each number is in the result it cites. A finding can pass that and still
be wrong, when two correct numbers don't belong together. This file checks for that:

  parts and total   effects per group must add up to the change they claim to split. And an
                    average can't be split by hand at all: share x average makes every big group look
                    like a driver, so it has to come from mix_vs_rate or find_causes.
  one date          a change by order date can't be explained with groups by review date
  what is left      if the strongest group explains only a third of a change, no finding may present
                    the reason as established
  what it claims    "fell most" and "not in the data" are looked up (core/claims.py)
  causes            every possible cause in the approved plan gets a verdict, and "supported" needs a
                    result that measures how much it explains (core/causes.py)

A finding that fails one of the first three goes back to Claude once and can't be "established".

Analogy: ticking each figure in a memo to its schedule, then checking that the schedules agree
with each other.
"""

import re

import sqlglot
from sqlglot import exp

import config
from core.claims import missing_problem, ranking_problem
from core.causes import event_against, measured_share, only_its_size, untested_dates, verdict_problem, whole_scans
from core.events import clear_events, event_note, event_problem, event_sentence, part_name
from core.provenance import is_plain_number, show
from schemas.analysis import AnalysisPlan, AnalysisResult, Finding, ProvenanceIssue
from schemas.context import DatasetContext
from tools.base import ToolResult
from tools.cause_tools import MAIN_CAUSE_PCT

EFFECT = re.compile(r"(^|_)(effect|contribution|impact)(_|$)", re.IGNORECASE)
TOTAL_ROW = re.compile(r"^(grand )?(total|all|overall)\b", re.IGNORECASE)
CAUSAL = re.compile(r"\b(explain\w*|caus\w+|because|due to|drove|driven|driver|behind|led to|reason)\b", re.IGNORECASE)
SPLITS = ("mix_vs_rate", "find_causes", "breakdown_by")


def cited(finding: Finding, results: dict[str, ToolResult]) -> dict[str, ToolResult]:
    """The usable results a finding rests on, by call id."""
    ids = dict.fromkeys(s for ref in finding.numbers for s in ref.sources)
    return {i: results[i] for i in ids if i in results and not results[i].error}


# ---------------------------------------------------------------------------
# Parts and total
# ---------------------------------------------------------------------------

def known_changes(results: dict[str, ToolResult], context: DatasetContext) -> list[tuple[str, float, bool]]:
    """(call id, change, does the metric add up across groups) for every change a tool measured without a filter."""
    found = []
    for cid, r in results.items():
        metric = context.metric(str(r.args.get("metric") or ""))
        if r.error or metric is None or r.args.get("filters"):
            continue
        for key in ("change", "total_change", "pct_change", "total_pct_change"):
            if is_plain_number(r.summary.get(key)):
                found.append((cid, float(r.summary[key]), metric.additive))
    return found


def effect_sums(r: ToolResult) -> dict[str, float]:
    """The sum of each effect column in a custom query, without its total row. Empty if rows are missing."""
    if r.tool != "run_sql" or r.row_count != len(r.rows) or len(r.rows) < 2:
        return {}
    rows = [row for row in r.rows if not any(isinstance(v, str) and TOTAL_ROW.match(v) for v in row.values())]
    return {c: sum(float(row[c]) for row in rows if is_plain_number(row.get(c))) for c in r.columns
            if EFFECT.search(c) and any(is_plain_number(row.get(c)) for row in rows)}


def part_problem(finding: Finding, results: dict[str, ToolResult], context: DatasetContext) -> str:
    changes = known_changes(results, context)
    own = cited(finding, results)
    if not changes or any(r.tool in SPLITS for r in own.values()):
        return ""
    for cid, r in own.items():
        for column, total in effect_sums(r).items():
            slack = 0.0006 * len(r.rows)   # each part may be rounded to 3 decimals
            match = [c for c in changes if abs(abs(total) - abs(c[1])) <= max(slack, 0.02 * abs(c[1]))]
            if not match:
                other, change, _ = changes[0]
                return (f"The parts in {cid} ('{column}') add up to {show(round(total, 4))}, but the change they should "
                        f"split is {show(change)} ({other}). They measure something else, or some parts are missing.")
            if not match[0][2]:
                return (f"{cid} splits the change in an average by hand ('{column}'). Share times average makes every "
                        "big group look like a driver. Take each group's effect from mix_vs_rate, or from find_causes.")
    return ""


# ---------------------------------------------------------------------------
# One date
# ---------------------------------------------------------------------------

def sql_dates(sql: str, context: DatasetContext) -> tuple[set[str], set[str]]:
    """(the tables a query reads, the date columns it uses), by their names in the semantic layer."""
    try:
        tree = sqlglot.parse_one(sql, read="duckdb")
    except sqlglot.errors.ParseError:
        return set(), set()
    tables = {t.name.lower().removeprefix(config.CLEAN_TABLE_PREFIX) for t in tree.find_all(exp.Table)}
    columns = {c.name.lower() for c in tree.find_all(exp.Column)}
    return tables, {d.split(".")[1] for d in context.date_columns()
                    if d.split(".")[0].lower() in tables and d.split(".")[1].lower() in columns}


def date_problem(finding: Finding, results: dict[str, ToolResult], context: DatasetContext) -> str:
    own = cited(finding, results)
    settled = context.analysis_date
    if own and settled and all(r.tool == "run_sql" for r in own.values()):
        used = [sql_dates(str(r.args.get("sql", "")), context) for r in own.values()]
        if all(dates and settled.split(".")[1].lower() not in dates for _, dates in used):
            return (f"The plan settles that rows are counted by {settled}, but this finding counts them by "
                    f"{', '.join(sorted(set().union(*(d for _, d in used))))}. That answers another question: it holds other rows. Keep "
                    f"the rows of the two periods by {settled}, and split those by the other date. For an event, find_causes "
                    "already did that: cite the stages in unusual_on_other_dates. Otherwise drop the finding.")
    for tool_id, r in own.items():
        by, metric = r.summary.get("dated_by"), context.metric(str(r.args.get("metric") or ""))
        if not by or metric is None:
            continue
        for cid, query in own.items():
            if query.tool != "run_sql":
                continue
            tables, dates = sql_dates(str(query.args.get("sql", "")), context)
            if metric.table.lower() in tables and dates and by.split(".")[1] not in dates:
                return (f"{tool_id} puts rows in months by {by}, but {cid} uses {', '.join(sorted(dates))}. The two can't "
                        f"explain each other. Use {by} in both.")
    return ""


# ---------------------------------------------------------------------------
# What is left to explain, and the causes in the plan
# ---------------------------------------------------------------------------

def best_explained(results: dict[str, ToolResult]) -> float | None:
    """How much of the change the strongest group explains, in %. None if nothing was scanned."""
    scans = whole_scans(results)
    found = [r.summary.get("top_explained_pct") for r in scans] + [e["explained_pct"] for _, e in clear_events(scans)]
    return max((f for f in found if f is not None), default=None)


def unexplained_problem(finding: Finding, results: dict[str, ToolResult]) -> str:
    best = best_explained(results)
    if best is None or best >= MAIN_CAUSE_PCT or not CAUSAL.search(f"{finding.headline} {finding.detail}"):
        return ""
    return (f"This gives a reason for the change, but the strongest group found explains only {best:g}% of it. Say that "
            "most of the change is unexplained, or find a cause that explains more.")


def fit_issues(result: AnalysisResult, results: dict[str, ToolResult], context: DatasetContext) -> list[ProvenanceIssue]:
    """Findings whose pieces don't fit together. The last check only matters for what claims to be established."""
    issues = []
    # A planned cause is a guess to test, so its name may turn out wrong. One that Claude adds is a claim.
    for where, text in [("", result.answer), *((f"Cause '{v.cause}': ", f"{'' if v.number else v.cause}. {v.reason}") for v in result.causes)]:
        if wrong := ranking_problem(text, results, context):
            issues.append(ProvenanceIssue(finding=0, value="", evidence="", kind="wrong_ranking", severity="warning", problem=where + wrong))
    for n, f in enumerate(result.findings, start=1):
        checks = [("parts_mismatch", part_problem(f, results, context)), ("mixed_dates", date_problem(f, results, context)),
                  ("wrong_ranking", ranking_problem(f"{f.headline} {f.detail}", results, context))]
        if f.confidence == "established":
            checks.append(("unexplained", unexplained_problem(f, results)))
        issues += [ProvenanceIssue(finding=n, value="", evidence="", kind=kind, severity="warning", problem=problem)
                   for kind, problem in checks if problem]
    return issues


def gap_issues(result: AnalysisResult, context: DatasetContext) -> list[ProvenanceIssue]:
    """Sentences that say something is not in the data when it is."""
    texts = [(n, f"{f.headline} {f.detail}") for n, f in enumerate(result.findings, start=1)]
    texts += [(0, t) for t in [result.answer, *result.caveats, *result.not_established]]
    return [ProvenanceIssue(finding=n, value="", evidence="", problem=f"Writing: {p}", severity="warning")
            for n, t in texts if (p := missing_problem(t, context))]


def cause_problems(result: AnalysisResult, plan: AnalysisPlan, results: dict[str, ToolResult],
                   context: DatasetContext | None = None) -> list[str]:
    """What is missing from the work on causes: the scan, or a verdict for a cause in the approved plan."""
    problems = []
    if any(s.tool == "find_causes" for s in plan.steps) and not any(r.tool == "find_causes" for r in results.values()):
        problems.append("The cause scan (find_causes) in the plan was never run.")
    verdicts = {c.number: c for c in result.causes}
    for n, cause in enumerate(plan.possible_causes, start=1):
        v = verdicts.get(n)
        if v is None:
            problems.append(f"Possible cause {n} has no verdict: {cause.cause}")
        elif v.verdict != "cant_tell" and not any(e in results and not results[e].error for e in v.evidence):
            problems.append(f"Possible cause {n} is '{v.verdict}' without a tool result that shows it: {cause.cause}")
    for v in result.causes:   # the ones Claude found along the way too
        share = measured_share(v, plan, results)
        problem = verdict_problem(v, share, only_its_size(v, plan, results, share))
        if against := event_against(v, plan, results):
            r, event = against
            problems.append(f"The cause '{v.cause}' is '{v.verdict}', but its own date shows an event. {event_sentence(event, part_name(r))} "
                            f"That accounts for {event['explained_pct']:g}% of the change. Rows held up by an event finish later, often "
                            "after the period, so what finished during the event can't rule it out. If this cause would do that, use "
                            "'supported' with the group 'under_way'; if it is something else, use 'not_measured'.")
        elif problem:
            problems.append(f"The cause '{v.cause}' {problem}")
        elif share is None and (dates := untested_dates(v, plan, results, context)):
            problems.append(f"The cause '{v.cause}' is 'ruled_out', but its test needs {' or '.join(dates)}, and no result in its "
                            "evidence looks at that. An event also hits what was already under way: check by that date, "
                            "including rows that started earlier, or use 'not_measured'.")
    return problems


def missed_event(result: AnalysisResult, plan: AnalysisPlan, results: dict[str, ToolResult]) -> tuple[str, str]:
    """(what to send back to Claude, the data note if it stays) when the findings leave out an event behind most of the change."""
    if plan.question_type != "driver":
        return "", ""
    scans = whole_scans(results)
    return event_problem(result, scans), event_note(result, scans)


def unexplained_note(results: dict[str, ToolResult]) -> str:
    """A data note, written by code, when most of a change has no explanation in the data."""
    best = best_explained(results)
    if best is None or best >= MAIN_CAUSE_PCT:
        return ""
    return (f"Most of the change is still unexplained: the strongest single group in the data accounts for {best:.0f}% of it.")
