"""
core/events.py: something happened to the records while the analysis looked elsewhere. No AI here.

find_causes looks for quiet or busy days on every date of a record (few deliveries in a week) and tests each one: what
share of the rows went wrong among those under way at that moment, next to the same cut a period earlier
(tools/cause_tools.py, under_way). This file makes sure that a clear answer from that test is not lost:

  clear_events()    the events that explain most of the change
  event_sentence()  such an event and its test in plain words
  told()            does a finding or the answer use it?
  event_problem()   if not, it goes back to Claude once
  event_note()      if it is still left out, code writes the data note itself

Analogy: a witness statement in the file. The report may weigh it, but it can't pretend that nobody saw anything.
"""

import re

import config
from core.formatting import format_period, format_value
from core.naming import words
from core.provenance import close_enough
from schemas.analysis import AnalysisResult
from tools.base import ToolResult

CLEAR_PCT = 50   # an event that explains at least this much of the change has to be in the answer


def clear_events(scans: list[ToolResult]) -> list[tuple[ToolResult, dict]]:
    """The events behind most of the change, strongest first, one per date column."""
    found = [(r, e) for r in scans for e in r.summary.get("unusual_on_other_dates", []) if (e.get("explained_pct") or 0) >= CLEAR_PCT]
    found.sort(key=lambda x: x[1]["explained_pct"], reverse=True)
    seen: dict[str, tuple[ToolResult, dict]] = {}
    for r, e in found:
        seen.setdefault(e["date_column"], (r, e))
    return list(seen.values())


def event_words(event: dict) -> str:
    """'by order delivered customer date, there were only 490 orders from 25 May 2018 to 31 May 2018 instead of about 1,790'."""
    table, column = event["date_column"].split(".", 1)
    few = "only " if event["rows"] < event["typical"] else ""
    return (f"by {words(column)}, there were {few}{event['rows']:,} {words(table)} from {format_period(event['from'], 'date')} to "
            f"{format_period(event['to'], 'date')} instead of about {event['typical']:,}")


def event_sentence(event: dict, part: str) -> str:
    """The event and what its test shows. part is what was counted ('Late')."""
    hit = event["stages"][1]
    table = words(event["date_column"].split(".")[0])
    before, began = (format_period(d, "date") for d in event["cut_at"])
    return (f"Counted {event_words(event)}. Of the {table} under way on {began}, {format_value(hit['share_b_pct'], 'percent')} "
            f"were {part} {table}, against {format_value(hit['share_a_pct'], 'percent')} of those under way on {before}.")


def told(result: AnalysisResult, event: dict) -> bool:
    """True when a finding or the answer rests on the event or on its test: it cites one of their numbers."""
    hit = event["stages"][1]
    own = [event["rows"], event["typical"], hit["value_b"], hit.get("share_b_pct")]
    cited = [n.value for f in result.findings for n in f.numbers] + [n.value for n in result.other_numbers]
    return any(close_enough(v, o) for v in cited for o in own if o)


def part_name(r: ToolResult) -> str:
    """What a scan counted: 'Late' from its filter, or 'cancelled' from the metric cancelled_flights made for the question."""
    if not r.args.get("filters"):
        name = words(str(r.args.get("metric") or ""))
        return re.sub(rf"\s*\b{re.escape(words((r.tables_used or [''])[0].removeprefix(config.CLEAN_TABLE_PREFIX)))}$", "", name) or name
    values = [v for f in (r.args.get("filters") or {}).values() for v in (f if isinstance(f, (list, tuple)) else [f])]
    return " or ".join(str(v) for v in values)


def event_problem(result: AnalysisResult, scans: list[ToolResult]) -> str:
    """An event that explains most of the change and that nobody mentions, or ''."""
    for r, e in clear_events(scans):
        if not told(result, e):
            return (f"find_causes found an event that no finding mentions. {event_sentence(e, part_name(r))} That accounts for "
                    f"{e['explained_pct']:g}% of the change. Make it a finding, with these numbers from find_causes. If a cause in "
                    "the plan would do this, say that the timing fits it, with confidence 'likely'.")
    return ""


def event_note(result: AnalysisResult, scans: list[ToolResult]) -> str:
    """The data note code writes when the event is still left out."""
    return next((f"Not covered by the findings. {event_sentence(e, part_name(r))}"
                 for r, e in clear_events(scans) if not told(result, e)), "")
