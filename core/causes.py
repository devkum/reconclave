"""
core/causes.py: checks around the list of possible causes. No AI here.

Claude suggests what could be behind a change (agents/cause_agent.py). Code looks after the rest:

  fact_lines()       before the list: how big the change is, whether that is normal, what else moved
  check_causes()     the list itself: does the data have what each test needs, is it a cause at all,
                     is it short and in plain words
  measured_share()   after the analysis: how much of the change does a cause explain, looked up in the
                     tool results
  settle_verdicts()  "supported" is only allowed when that share is a fair part of the change

The last one matters most. Something can really have happened and still not be the reason, and a
sentence that sounds right is not a measurement.

Analogy: a detective may suspect anyone, but the file needs a motive that can be checked, and an
alibi or a fingerprint before a name goes in the report.
"""

import json
import re
from collections import Counter

from core.events import clear_events
from core.formatting import even_decimals, format_change, format_period, format_value
from core.naming import filter_words, label, words
from schemas.analysis import AnalysisPlan, AnalysisResult, CauseVerdict, PossibleCause
from schemas.context import DatasetContext
from tools.base import ToolResult

MAX_CAUSES = 5
MAX_WORDS = {"cause": 16, "expect": 20, "test": 20}   # the prompt asks for a little less
FAIR_SHARE_PCT = 25      # a cause that explains less than this is not "supported"
NO_SHARE_PCT = 10        # a cause that explains less than this is ruled out: the number moved the same without it
CLEAR_SHARE_PCT = 50     # a cause that explains more than this can't be waved away
MANY_FACTS = 8
UNDER_WAY = "under_way"   # the group that stands for an event: the rows on their way when it began
CODE_NAME = re.compile(r"\b[A-Za-z]\w*\.[A-Za-z]\w*\b|\b\w*[A-Za-z0-9]_\w+\b")   # orders.city, delivery_result


# ---------------------------------------------------------------------------
# Before the list: the facts
# ---------------------------------------------------------------------------

def fact_lines(facts: dict, context: DatasetContext) -> list[str]:
    """What change_facts() measured, as short sentences for Claude and for the reviewer."""
    unit = lambda name: (context.metric(name).unit or "") if context.metric(name) else ""
    name = facts["metric"]
    a, b = format_period(facts["period_a"]), format_period(facts["period_b"])
    change, usual = facts["pct_change"], facts["usual_move_pct"]
    values = [facts["value_a"], facts["value_b"]]
    before, after = even_decimals(values, [format_value(v, unit(name)) for v in values])
    part = f" ({filter_words(facts['filter'])})" if facts.get("filter") else ""
    size = (f"{label(name)}{part} went from {before} in {a} to {after} in {b}"
            + (f" ({format_change(change, 'percent')})." if change is not None else "."))
    if change is not None and usual is not None:
        normal = format_value(usual, "percent")
        size += (f" That is no more than its usual monthly move ({normal})." if abs(change) <= usual else
                 f" It usually moves about {normal} from one month to the next.")
    lines = [size]
    if "all_a" in facts:   # more late orders, or just more orders?
        whole = words(facts["table"] if name == context.question_metric else name)
        lines.append(f"Its share of the total went from {format_value(facts['share_of_all_a_pct'], 'percent')} to "
                     f"{format_value(facts['share_of_all_b_pct'], 'percent')}. The total, {whole}, moved "
                     f"{format_change(100 * (facts['all_b'] / facts['all_a'] - 1), 'percent')}.")
    counted = words(name if name == context.question_metric else facts["table"])
    for d in facts["unusual_days"]:
        lines.append(f"{format_period(d['day'], 'date')} was unusual: {d['rows']:,} {counted} instead of "
                     f"about {d['typical']:,.0f} on that weekday.")
    for e in facts.get("other_dates", []):
        few = "few" if e["rows"] < e["typical"] else "many"
        lines.append(f"Counted by {words(e['date_column'].split('.')[-1])}, {format_period(e['from'], 'date')} to "
                     f"{format_period(e['to'], 'date')} had unusually {few} {words(e['date_column'].split('.')[0])}: {e['rows']:,} "
                     f"instead of about {e['typical']:,}.")
    moved, calm = [], []
    for m in facts["other_metrics"][:MANY_FACTS]:
        usual = m["usual_move_pct"]
        text = f"{words(m['metric'])} {format_change(m['pct_change'], 'percent')}"
        if usual is not None and abs(m["pct_change"]) <= 1.5 * usual:
            calm.append(text)
        else:
            moved.append(text + (f" (usually about {format_value(usual, 'percent')})" if usual is not None else ""))
    if moved:
        lines.append("Also moved: " + ", ".join(moved) + ".")
    if calm:
        lines.append("Moved about as usual: " + ", ".join(calm) + ".")
    return lines


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------

def find_name(name: str, context: DatasetContext) -> str | None:
    """A metric or column as the semantic layer writes it ('orders.city'), or None if the data doesn't have it."""
    name = name.strip().strip("`\"").lower()
    metrics = {m.name.lower(): m.name for m in context.metrics}
    if name in metrics:
        return metrics[name]
    columns = [f"{c.table}.{c.column}" for c in context.columns] + [f"{d.table}.{d.name}" for d in context.derived]
    return next((c for c in columns if c.lower() == name or c.split(".")[1].lower() == name), None)


def only_changes_the_date(names: list[str], plan: AnalysisPlan, context: DatasetContext) -> bool:
    """
    True when a test only counts the same number by another date. The plan settles which date counts; what is left
    is a question about method, not something that happened.
    """
    metric = context.metric(plan.metric)
    columns = [n for n in names if "." in n and n != plan.date_column]
    if metric is None or not plan.date_column or plan.date_column.split(".")[0] == metric.table or not columns:
        return False
    others = [n for n in names if "." not in n and n != plan.metric]
    return not others and all(c in context.date_columns() and c.split(".")[0] == metric.table for c in columns)


def plain(text: str, context: DatasetContext) -> str:
    """Column and metric names written as words: 'orders.delivery_result' -> 'delivery result'. Other text is left alone."""
    def swap(match):
        found = find_name(match.group(0), context)
        return words(match.group(0).split(".")[-1]) if found or "_" in match.group(0) else match.group(0)
    return CODE_NAME.sub(swap, text.strip())


def check_causes(causes: list[PossibleCause], plan: AnalysisPlan,
                 context: DatasetContext) -> tuple[list[PossibleCause], list[str], list[str]]:
    """
    (the list to show, problems worth sending back to Claude, what code left out and why). A cause whose test needs a
    column that doesn't exist is kept, but marked as one this data can't test.
    """
    kept, problems, dropped, seen = [], [], [], set()
    for c in causes:
        c = c.model_copy(update={"cause": plain(c.cause, context), "test": plain(c.test, context),
                                 "expect": plain(c.expect, context)})
        if not c.cause or c.cause.lower() in seen:
            continue
        seen.add(c.cause.lower())
        found = {n: find_name(n, context) for n in c.columns}
        missing = [n for n, real in found.items() if real is None]
        c.columns = list(dict.fromkeys(real for real in found.values() if real))
        if only_changes_the_date(c.columns, plan, context):
            dropped.append(f"{c.cause} (it only changes the date, which the plan already sets)")
            problems.append(f"'{c.cause}' only changes the date the rows are counted by. That is settled, and not a cause.")
            continue
        if c.testable and missing:
            c.testable, c.test = False, "This data has no " + " or ".join(words(n.split(".")[-1]) for n in missing) + "."
        elif c.testable and not c.columns:
            problems.append(f"'{c.cause}' names no column. Name what the test needs, or set testable to false.")
        elif c.testable and not c.expect:
            problems.append(f"'{c.cause}' doesn't say what the data would show if it were true.")
        for part, limit in MAX_WORDS.items():
            count = len(getattr(c, part).split())
            if count > limit:
                problems.append(f"'{c.cause}': {part} is {count} words long. Keep it under {limit}.")
        kept.append(c)
    kept.sort(key=lambda c: not c.testable)   # stable: the most likely stays first
    for c in kept[MAX_CAUSES:]:
        dropped.append(f"{c.cause} (more than {MAX_CAUSES} causes)")
    return kept[:MAX_CAUSES], problems, dropped


# ---------------------------------------------------------------------------
# The verdicts
# ---------------------------------------------------------------------------

def same(a, b) -> bool:
    return str(a).strip().lower() == str(b).strip().lower()


def common_filters(results: dict[str, ToolResult], metric: str) -> dict | None:
    """The one filter most tool calls on a metric share ("late orders"), when the question is about a part of it."""
    calls = [r for r in results.values() if r.args.get("metric") == metric and not r.error]
    used = Counter(json.dumps(r.args["filters"], sort_keys=True) for r in calls if r.args.get("filters"))
    if not used:
        return None
    filters, n = used.most_common(1)[0]
    return json.loads(filters) if 2 * n > len(calls) else None


def whole_scans(results: dict[str, ToolResult]) -> list[ToolResult]:
    """
    The cause scans of the change the question is about. A scan with a filter only counts when the question itself is about
    that part ("why did late orders rise?"): a look inside one city says nothing about the total.
    """
    found = [r for r in results.values() if r.tool == "find_causes" and not r.error]
    return [r for r in found if not r.args.get("filters") or
            r.args["filters"] == common_filters(results, r.args.get("metric", ""))]


def whole_change(results: dict[str, ToolResult], plan: AnalysisPlan) -> list[ToolResult]:
    """The results that split the whole change the question is about: same metric, periods and part."""
    scan = next(iter(sorted(whole_scans(results), key=lambda r: bool(r.args.get("filters")))), None)
    part = (scan.args.get("filters") if scan else plan.filters) or None
    target = (tuple(scan.args.get(k) for k in ("metric", "period_a", "period_b")) if scan else
              (plan.metric, plan.period_a, plan.period_b) if plan.metric else None)
    return [r for r in results.values() if target and not r.error and (r.args.get("filters") or None) == part
            and (r.args.get("metric") or r.args.get("total_metric"), r.args.get("period_a"), r.args.get("period_b")) == target]


def share_in(r: ToolResult, column: str, value: str | None, about: set[str]) -> float | None:
    """How much of the change one result gives to a group, in % of the change. None if the group isn't in it."""
    part = lambda effect, total: 100 * effect / total if effect is not None and total else None
    if r.tool == "find_causes":
        if value is None and same(column, UNDER_WAY):
            return max((e["explained_pct"] for e in r.summary.get("unusual_on_other_dates", []) if "explained_pct" in e), default=None)
        if value is None and same(column, "unusual_days"):
            rows = [x for x in r.rows if x["factor"] == "unusual_days"]
        elif value is not None:
            rows = [x for x in r.rows if same(x["factor"], column) and same(x["group"], value)]
        else:   # only the group's name: fine as long as one column has it, or the cause says which column
            rows = [x for x in r.rows if same(x["group"], column)]
            rows = [x for x in rows if x["factor"].lower() in about] or rows
            if not rows:   # a whole split ("seller_state"): its strongest group stands for it
                best = next((b for c, b in r.summary.get("best_group_per_split", {}).items() if same(c, column)), None)
                return best["explained_pct"] if best else None
        return rows[0]["explained_pct"] if len(rows) == 1 else None
    dimension = str(r.args.get("dimension") or "").split(".")[-1]
    if r.tool in ("mix_vs_rate", "breakdown_by") and value is not None and same(dimension, column):
        row = next((x for x in r.rows if same(x["segment"], value)), None)
        key, total = ("total_effect", "change") if r.tool == "mix_vs_rate" else (
            "effect_on_total" if "effect_on_total" in r.columns else "change", "total_change")
        if r.tool == "breakdown_by" and key == "change" and "contribution_pts" not in r.columns:
            return None   # an average: a segment's own change says nothing about the total
        return part(row.get(key), r.summary.get(total)) if row else None
    if r.tool == "mix_vs_rate" and value is None and same(dimension, column):
        return part(r.summary.get("mix_effect"), r.summary.get("change"))
    if r.tool == "decompose_metric" and value is None:
        row = next((x for x in r.rows if same(x["component"], column)), None)
        return part(row["effect_on_total"], r.summary.get("total_change")) if row else None
    return None


def splits_of(cause: PossibleCause | None, results: dict[str, ToolResult], plan: AnalysisPlan) -> list[str]:
    """The splits a planned cause needs that the cause scan has measured, by column name."""
    scanned = {c.lower() for r in whole_change(results, plan) if r.tool == "find_causes"
               for c in r.summary.get("best_group_per_split", {})}
    names = [c.split(".")[-1] for c in cause.columns] if cause else []
    return [n for n in dict.fromkeys(names) if n.lower() in scanned]


def may_infer(verdict: CauseVerdict, cause: PossibleCause | None, results: dict[str, ToolResult]) -> bool:
    """
    May a scanned split stand for a cause that names no group? Not when Claude tested it with a query of its own: "new
    sellers scored lower" is about the age of a seller, and the share of sellers in São Paulo says nothing about it.
    """
    return cause is not None and cause.testable and not any(e in results and results[e].tool == "run_sql" for e in verdict.evidence)


def measured_on(verdict: CauseVerdict, plan: AnalysisPlan, results: dict[str, ToolResult]) -> str:
    """The group a cause's share belongs to ('Late', 'SP', 'unusual_days'), so a percentage never stands without its owner."""
    column, _, value = (x.strip().strip("'\"") for x in verdict.group.partition("="))
    if value:
        return value
    if same(column, UNDER_WAY) and (events := clear_events(whole_scans(results))):
        return f"under way on {format_period(events[0][1]['from'], 'date')}"
    wanted = [column.split(".")[-1]] if column else splits_of(cause_of(verdict, plan), results, plan)
    for r in whole_change(results, plan):
        for name, best in r.summary.get("best_group_per_split", {}).items():
            if any(same(name, w) for w in wanted):
                return str(best["group"])
    return wanted[0] if wanted else ""


def measured_share(verdict: CauseVerdict, plan: AnalysisPlan, results: dict[str, ToolResult]) -> float | None:
    """How much of the change this cause explains according to the tool results, 0 to 100, or None if nothing measured it."""
    cause, group = cause_of(verdict, plan), verdict.group.strip()
    if not group and may_infer(verdict, cause, results) and len(splits := splits_of(cause, results, plan)) == 1:
        group = splits[0]   # it names no group, but its test needs exactly one split that was scanned
    if not group:
        return None
    column, _, value = (x.strip().strip("'\"") for x in group.partition("="))
    column = column.split(".")[-1]
    planned = cause.columns if cause else []
    about = {c.split(".")[-1].lower() for c in planned}
    order = ("find_causes", "mix_vs_rate", "breakdown_by", "decompose_metric")
    for r in sorted((r for r in whole_change(results, plan) if r.tool in order), key=lambda r: order.index(r.tool)):
        share = share_in(r, column, value or None, about)
        if share is not None:
            return round(max(0.0, min(100.0, share)), 1)
    return None


def only_its_size(verdict: CauseVerdict, plan: AnalysisPlan, results: dict[str, ToolResult], share: float | None) -> bool:
    """
    True when the group explains no more than its own size: São Paulo sellers hold 68% of the reviews and "explain" 44% of
    the drop, because any big group does. It moved like all the others, so it is not what caused the change.
    """
    if share is None:
        return False
    column, _, value = (x.strip().strip("'\"") for x in (verdict.group or "").partition("="))
    column = column.split(".")[-1]
    for r in whole_change(results, plan):
        if r.tool != "find_causes":
            continue
        rows = [x for x in r.rows if (same(x["factor"], column) and same(x["group"], value)) or (not value and same(x["group"], column))]
        if not rows:
            wanted = [column] if column else splits_of(cause_of(verdict, plan), results, plan)
            rows = [b for c, b in r.summary.get("best_group_per_split", {}).items() if any(same(c, w) for w in wanted)
                    and (not value or same(b["group"], value))]
        if len(rows) == 1 and rows[0].get("beyond_size_pct") is not None:
            return rows[0]["beyond_size_pct"] <= 0
    return False


def cause_of(verdict: CauseVerdict, plan: AnalysisPlan) -> PossibleCause | None:
    return plan.possible_causes[verdict.number - 1] if 0 < verdict.number <= len(plan.possible_causes) else None


def verdict_problem(v: CauseVerdict, share: float | None, by_size: bool = False) -> str:
    """Why this verdict can't stand, or ''."""
    fair = fair_verdict(v.verdict, share, by_size)
    group = v.group.strip() or "its strongest group"
    if v.verdict == "supported" and share is None:
        return ("is 'supported', but no result measures how much of the change it explains. Name its group in `group`, get it "
                "from find_causes, mix_vs_rate, breakdown_by or decompose_metric without filters, or use 'not_measured'.")
    if v.verdict in ("minor", "ruled_out") and share is not None and share >= CLEAR_SHARE_PCT and not by_size:
        return (f"is '{v.verdict}', but leaving out {group} takes away {share:g}% of the change. If {group} "
                "is this cause, look again. If the cause is about another group, name that one in `group` ('column = value'). If it only "
                "happened at the same time, empty `group` and use 'not_measured'.")
    if fair == v.verdict:
        return ""
    if by_size:
        return (f"is '{v.verdict}', but {group} explains no more of the change than its own size, so it moved like all the "
                f"others. Use '{fair}'.")
    return (f"is '{v.verdict}', but {group} explains {share:g}% of the change. Under {NO_SHARE_PCT}% is 'ruled_out', from there "
            f"to {FAIR_SHARE_PCT}% is 'minor'. Use '{fair}'.")


def fair_verdict(verdict: str, share: float | None, by_size: bool = False) -> str:
    """
    The verdict that goes with a measured share, so the same cause doesn't end as "ruled out" in one run and "explains
    little" in the next. It only ever lowers a verdict: the days around Black Friday explain a third of a drop, but whether
    that supports "first-time buyers rated lower" is about what the days stand for, and code can't read that.
    """
    if share is None:
        return "not_measured" if verdict == "supported" else verdict
    if verdict == "cant_tell":
        return verdict
    if share < NO_SHARE_PCT or by_size:
        return "ruled_out"
    return "minor" if share < FAIR_SHARE_PCT else verdict


def untested_dates(v: CauseVerdict, plan: AnalysisPlan, results: dict[str, ToolResult], context: DatasetContext | None) -> list[str]:
    """
    The dates a cause's test needs that none of its evidence looked at, when it is ruled out. A strike that began on 21 May
    can't be ruled out by orders placed after 21 May: it hit the orders already on the road, and only their delivery dates
    show that. One of the planned dates is enough.
    """
    cause = cause_of(v, plan)
    if context is None or cause is None or v.verdict != "ruled_out" or v.explains_pct is not None:
        return []
    dates = {f"{c.table}.{c.column}" for c in context.columns_with_role("timestamp")}
    needed = [c for c in cause.columns if c in dates and c != context.analysis_date
              and c.split(".")[-1] != getattr(context.table(c.split(".")[0]), "time_column", None)]
    looked = " ".join(sql for e in v.evidence if e in results and not results[e].error for sql in results[e].sql).lower()
    return [] if any(c.split(".")[-1].lower() in looked for c in needed) else needed


def event_against(v: CauseVerdict, plan: AnalysisPlan, results: dict[str, ToolResult]) -> tuple[ToolResult, dict] | None:
    """
    The event that stands against this verdict: the cause is waved away, its test needs a date, and by that date something
    happened that explains most of the change. The strike may have the wrong name, but it can't be "ruled out".
    """
    cause = cause_of(v, plan)
    if cause is None or v.verdict not in ("ruled_out", "minor", "cant_tell"):
        return None
    return next(((r, e) for r, e in clear_events(whole_scans(results)) if e["date_column"] in cause.columns), None)


def settle_verdicts(result: AnalysisResult, plan: AnalysisPlan, results: dict[str, ToolResult],
                    context: DatasetContext | None = None) -> list[str]:
    """
    Look up what each cause explains, and correct verdicts the results don't allow. Causes this data can't test get
    their verdict from code. Returns what was changed, for the log.
    """
    changed = []
    for v in result.causes:
        share = measured_share(v, plan, results)
        if not v.group.strip() and v.verdict in ("ruled_out", "minor") and (share or 0) >= CLEAR_SHARE_PCT:
            share = None   # São Paulo's share says nothing against "more orders to distant states"
        v.explains_pct = share
        v.only_its_size = only_its_size(v, plan, results, share)
        v.measured_on = measured_on(v, plan, results) if share is not None else ""
        new = fair_verdict(v.verdict, share, v.only_its_size)
        if new == "ruled_out" and untested_dates(v, plan, results, context):
            new = "not_measured"
        if event_against(v, plan, results):
            new = "not_measured"
        if new in ("not_measured", "cant_tell"):   # no percentage beside "effect not measured"
            v.explains_pct, v.only_its_size, v.measured_on = None, False, ""
        if new != v.verdict:
            changed.append(f"{v.cause}: {v.verdict} -> {new}")
            v.verdict = new
    return changed


def add_untestable(result: AnalysisResult, plan: AnalysisPlan) -> None:
    """A verdict for the causes that were marked as impossible to test with this data."""
    given = {v.number for v in result.causes}
    for n, c in enumerate(plan.possible_causes, start=1):
        if not c.testable and n not in given:
            result.causes.append(CauseVerdict(number=n, cause=c.cause, verdict="cant_tell", reason=c.test or "The data has nothing on it."))
