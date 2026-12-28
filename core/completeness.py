"""
core/completeness.py: does the answer leave out something the reader needs? No AI here.

core/provenance.py and core/consistency.py look for what is wrong. An answer can be right in every number and still
say too little. The first round of the evals showed four ways, each on more than one dataset:

  before and after   "up 142%", without the 521 and the 1,261 behind it
  every unusual day  the storm of 9 February is named, the one of 8 February with more cancellations is not
  an outside event   deliveries stopped everywhere at once, nothing in the data explains it, and the answer
                     doesn't say that this points to something outside the business
  a gap untested     "referral customers cancel most", without a test of whether such a gap is chance

What is missing goes back to Claude once. If it is still missing, code writes it as a data note, from the tool results.

Analogy: the last read of a memo by a colleague who only asks "and how much was it before?".
"""

import re
from dataclasses import dataclass

from core.causes import whole_scans
from core.events import clear_events, event_words
from core.formatting import even_decimals, format_period, format_value
from core.naming import filter_words, label
from core.provenance import rounds_to, text_numbers
from schemas.analysis import AnalysisPlan, AnalysisResult
from schemas.context import DatasetContext
from tools.base import ToolResult, filters_label, parse_filters
from tools.cause_tools import MAIN_CAUSE_PCT

GAP_TESTS = ("check_groups", "check_change")
SAME_SIZE = 0.2      # a day counts as part of the event with at least this much of the biggest day's excess
OUTSIDE = re.compile(r"\b(outside|external|disrupt\w*|strikes?|storms?|weather|snow\w*|outages?|holidays?|shutdowns?|clos(?:ure|ed)s?|"
                     r"blockades?|public event|beyond the (?:company|business)'?s? control)\b", re.IGNORECASE)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MONTH = r"(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_JOIN = r"\s*(?:,\s*and|,|and|&|to|until|through|-|\u2013)\s*"
DAYS_NAMED = [re.compile(rf"\b(?P<days>{_DAY}(?:{_JOIN}{_DAY})*)\s+(?:of\s+)?{_MONTH}", re.IGNORECASE),
              re.compile(rf"\b{_MONTH}\s+(?P<days>{_DAY}(?:{_JOIN}{_DAY})*)(?![\d,.]*\d)", re.IGNORECASE)]


@dataclass
class Gap:
    """One thing the answer leaves out: what Claude is asked, and the data note if it stays out."""

    problem: str
    note: str


def visible_text(result: AnalysisResult) -> str:
    return " ".join([result.answer, *(f"{f.headline} {f.detail}" for f in result.findings)])


def main_scan(plan: AnalysisPlan, results: dict[str, ToolResult]) -> ToolResult | None:
    """The cause scan of the change in the question, or the comparison of the two periods if there was no scan."""
    scans = whole_scans(results)
    compared = [r for r in results.values() if r.tool == "compare_periods" and not r.error
                and (r.args.get("filters") or None) == plan.filters]
    found = scans + compared
    return next((r for r in found if r.args.get("metric") == plan.metric), next(iter(found), None))


# ---------------------------------------------------------------------------
# Before and after
# ---------------------------------------------------------------------------

def before_after_gap(result: AnalysisResult, plan: AnalysisPlan, results: dict[str, ToolResult], context: DatasetContext) -> Gap | None:
    scan = main_scan(plan, results)
    if scan is None or None in (a := scan.summary.get("value_a"), b := scan.summary.get("value_b")):
        return None
    s = scan.summary
    # The pair as amounts, or as shares of the whole ("4.4% of all orders were late, then 6.5%").
    pairs = [(a, b)] + ([(s["share_of_all_a_pct"], s["share_of_all_b_pct"])] if "share_of_all_a_pct" in s else [])
    said = text_numbers(visible_text(result))
    has = lambda actual: any(rounds_to(v, actual) or abs(abs(v) - abs(actual)) <= allowed for _, v, allowed in said)
    if any(has(x) and has(y) for x, y in pairs):
        return None
    metric = context.metric(str(scan.args["metric"]))
    before, after = even_decimals([a, b], [format_value(v, metric.unit if metric else "") for v in (a, b)])
    part = scan.args.get("filters")
    of = f" ({filter_words(filters_label(parse_filters(context, part)))})" if part else ""
    size = (f"{label(scan.args['metric'])}{of} went from {before} in {format_period(scan.args['period_a'])} to {after} in "
            f"{format_period(scan.args['period_b'])}.")
    return Gap("The answer doesn't give the number before and the number after, so nobody can see how big the change is. "
               f"{size} Put both in the answer.", size)


# ---------------------------------------------------------------------------
# Every unusual day
# ---------------------------------------------------------------------------

def days_named(text: str) -> set[tuple[int, int]]:
    """The (month, day) pairs a text names: '8 and 9 February', 'Feb 8-9', '2013-02-08'."""
    found = {(int(m), int(d)) for m, d in re.findall(r"\b\d{4}-(\d\d)-(\d\d)\b", text)}
    for pattern in DAYS_NAMED:
        for match in pattern.finditer(text):
            month = _MONTHS.index(match["month"].lower()) + 1
            days = [int(d) for d in re.findall(r"\d+", match["days"])]
            if re.search(r"to|until|through|-|\u2013", re.sub(r"\d(?:st|nd|rd|th)", "0", match["days"])):
                days += range(min(days), max(days) + 1)
            found |= {(month, d) for d in days}
    return found


def big_days(scans: list[ToolResult]) -> list[dict]:
    """
    The unusual days behind most of the change, by date. Empty if unusual days explain less than that, or if an event on
    another date is behind it: orders placed on 15 to 17 May came late because deliveries stopped on the 25th, so the
    25th is the date that matters.
    """
    for r in [] if clear_events(scans) else scans:
        if any(row.get("factor") == "unusual_days" and row["explained_pct"] >= MAIN_CAUSE_PCT for row in r.rows):
            extra = {d["day"]: d["rows"] - d["typical"] for d in r.summary.get("unusual_days", [])}
            most = max(extra.values(), key=abs, default=0)
            return sorted((d for d in r.summary.get("unusual_days", []) if extra[d["day"]] * most > 0
                           and abs(extra[d["day"]]) >= SAME_SIZE * abs(most)), key=lambda d: d["day"])
    return []


def days_gap(result: AnalysisResult, scans: list[ToolResult]) -> Gap | None:
    days = big_days(scans)
    key = lambda d: (int(d["day"][5:7]), int(d["day"][8:10]))
    in_answer, anywhere = days_named(result.answer), days_named(visible_text(result))
    missing = [d for d in days if key(d) not in anywhere]
    if not missing and any(key(d) in in_answer for d in days):   # the answer names one: then it names them all
        missing = [d for d in days if key(d) not in in_answer]
    if not missing:
        return None
    listed = "; ".join(f"{format_period(d['day'], 'date')}: {d['rows']:,} instead of about {d['typical']:,.0f}" for d in days)
    return Gap(f"Most of the change sits on {'these days' if len(days) > 1 else 'one day'}, and the answer doesn't name "
               f"{'all of them' if len(days) > 1 else 'it'}. {listed}. Name every one.", f"Most of the change sits on: {listed}.")


# ---------------------------------------------------------------------------
# Something outside the business
# ---------------------------------------------------------------------------

def outside_gap(result: AnalysisResult, scans: list[ToolResult]) -> Gap | None:
    """A sudden slowdown that explains most of the change, that no group explains, and that nobody calls an outside event."""
    for r, event in clear_events(scans):
        own_group = any(row["beyond_size_pct"] >= MAIN_CAUSE_PCT for row in r.rows if row.get("factor") != "unusual_days")
        if event["rows"] >= event["typical"] or own_group or OUTSIDE.search(visible_text(result)):
            continue
        what = event_words(event)
        dates = f"from {format_period(event['from'], 'date')} to {format_period(event['to'], 'date')}"
        return Gap(f"A sudden slowdown explains most of the change ({what}), and no single group in the data explains it. A slowdown "
                   "that hits everywhere at once likely comes from outside the business. Say so in the answer or in that finding, "
                   "with the word 'likely', and say that the data doesn't show what it was. If a well-known public event fits the "
                   "place and the dates, name it as a possibility.",
                   f"The slowdown {dates} hit all groups and no single one explains it, so it likely comes from a disruption outside "
                   "the business. The data does not show what it was.")
    return None


# ---------------------------------------------------------------------------
# A gap between groups
# ---------------------------------------------------------------------------

def untested_gap(plan: AnalysisPlan, results: dict[str, ToolResult]) -> Gap | None:
    if plan.question_type != "comparison" or "is_it_real" not in plan.checks:
        return None
    if any(r.tool in GAP_TESTS and not r.error for r in results.values()):
        return None
    return Gap("The plan asks whether the gap between the groups is real, and no result tests it. Run check_groups with one row per "
               "customer, order or whatever is compared. If it says 'could be noise', the answer is that there is no clear difference.",
               "The gap between the groups was not tested, so it may be chance.")


def missing_parts(result: AnalysisResult, plan: AnalysisPlan, results: dict[str, ToolResult], context: DatasetContext) -> list[Gap]:
    """Everything the answer leaves out, in the order a reader would ask."""
    if plan.question_type != "driver":
        gaps = [untested_gap(plan, results)]
    else:
        scans = whole_scans(results)
        gaps = [before_after_gap(result, plan, results, context), days_gap(result, scans), outside_gap(result, scans)]
    return [g for g in gaps if g is not None]
