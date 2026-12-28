"""Tests for what an answer may not leave out (core/completeness.py) and for the fixes after the first round of the evals."""

from datetime import date, timedelta

import duckdb
import pytest

import orchestrator
from agents.analytics_agent import SUBMIT, measure_again, propose_plan, run_analysis
from agents.definition_agent import definition_note, metric_for, with_definition
from core import approved, database, ingestion, stats
from core.completeness import days_named, missing_parts
from core.logger import RunLogger
from core.unique_counts import id_columns, unique_count_issues
from schemas.analysis import AnalysisPlan, AnalysisResult, Definition
from schemas.context import DatasetContext
from tests.fakes import FakeLLM, tool
from tools.base import ToolResult
from tools.registry import run_tool

JAN_FEB = {"period_a": "2025-01", "period_b": "2025-02"}


def column(name, role, table="trips"):
    return {"table": table, "column": name, "role": role, "description": name}


CONTEXT = DatasetContext.model_validate({
    "domain_summary": "Ferry trips.", "relationships": [], "default_grain": "day", "date_rules": [],
    "tables": [{"table": "trips", "grain": "one row per ferry trip", "description": "", "time_column": "day"}],
    "columns": [column("day", "timestamp"), column("trip", "id"), column("harbour", "dimension"), column("left_at", "text")],
    "metrics": [{"name": "trip_count", "description": "Trips", "table": "trips", "expression": "COUNT(*)", "unit": "count",
                 "additive": True}]})
WAYS = {"word": "cancelled", "ways": [
    {"meaning": "Trips that never left.", "table": "trips", "condition": "left_at = 'NA'", "miscounts": "Trips nobody wrote down."},
    {"meaning": "All trips from the north.", "table": "trips", "condition": "harbour = 'North'", "miscounts": "Trips that did leave."}]}
CANCELLED = Definition(**WAYS, choice=1, reason="They never left.")
SCAN = {"metric": "cancelled_trips", **JAN_FEB}
PLAN = AnalysisPlan(question="Why were more trips cancelled?", metric="cancelled_trips", definition=CANCELLED,
                    steps=[{"step": "Scan", "tool": "find_causes"}], **JAN_FEB)


@pytest.fixture(scope="module")
def ferries(tmp_path_factory):
    """100 trips a day, 6 cancelled. A storm cancels 90 on Saturday 8 and 60 on Sunday 9 February. Trip numbers are used again every day."""
    path = tmp_path_factory.mktemp("ferries") / "ferries.duckdb"
    rows = []
    for n in range(59):
        day = date(2025, 1, 1) + timedelta(days=n)
        off = {date(2025, 2, 8): 90, date(2025, 2, 9): 60}.get(day, 6 if day.weekday() < 5 else 1)
        rows += [(day, trip, "North" if trip % 2 else "South", "NA" if trip < off else "08:00") for trip in range(100)]
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE trips (day DATE, trip INTEGER, harbour VARCHAR, left_at VARCHAR)")
        con.executemany("INSERT INTO trips VALUES (?, ?, ?, ?)", rows)
    return path


@pytest.fixture(scope="module")
def scan(ferries):
    r = run_tool("find_causes", SCAN, with_definition(CONTEXT, CANCELLED), ferries)
    assert not r.error, r.error
    return r


def result(answer: str, *numbers, **extra) -> AnalysisResult:
    return AnalysisResult.model_validate({
        "answer": answer, "caveats": [], "not_established": [], "next_questions": [], "findings": [],
        "other_numbers": [{"value": v, "label": label, "evidence": e} for v, label, e in numbers], **extra})


# ---------------------------------------------------------------------------
# Counting things that have no id of their own
# ---------------------------------------------------------------------------

def test_a_number_that_is_used_again_is_no_id(ferries):
    query = run_tool("run_sql", {"sql": "SELECT COUNT(*) AS trips FROM trips WHERE left_at = 'NA'", "title": "Cancelled trips"},
                     CONTEXT, ferries)
    with database.get_reader(ferries) as con:
        assert id_columns(CONTEXT, con) == {}
    said = result("x", (query.rows[0]["trips"], "Trips cancelled", "t1"))
    assert unique_count_issues(said, {"t1": query}, CONTEXT, ferries) == []   # it said: only 90 different trips


def test_a_number_that_never_repeats_is_an_id(tmp_path):
    path = tmp_path / "a.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE trips AS SELECT range AS trip FROM range(50)")
    with database.get_reader(path) as con:
        assert id_columns(CONTEXT, con) == {"trip": ["trip"]}


# ---------------------------------------------------------------------------
# The same dates on every computer
# ---------------------------------------------------------------------------

def load(tmp_path, text: str):
    (tmp_path / "csv").mkdir()
    (tmp_path / "csv" / "trips.csv").write_text(text)
    ingestion.load_csvs(tmp_path / "csv", db_path=tmp_path / "t.duckdb")
    with database.get_reader(tmp_path / "t.duckdb") as con:
        return con.execute("SELECT left_at FROM trips ORDER BY 1").fetchall(), ingestion.profile_table(con, "trips")


def test_times_follow_the_local_dates_in_the_same_file(tmp_path):
    rows = [(d, h) for d in range(1, 28) for h in range(5, 24)]
    text = "year,month,day,left_at\n" + "\n".join(
        f"2013,2,{d},2013-02-{d + (h + 5) // 24:02d}T{(h + 5) % 24:02d}:00:00Z" for d, h in rows)
    times, profile = load(tmp_path, text)
    assert {(t.day, t.hour) for (t,) in times} == set(rows)   # evening trips stay on their own day
    assert "America/New_York" in profile.columns[3].note and profile.columns[3].data_type == "TIMESTAMP"


def test_times_without_local_dates_are_read_in_utc(tmp_path):
    times, profile = load(tmp_path, "trip,left_at\n1,2013-02-08T23:30:00-05:00\n2,2013-02-08T12:00:00Z\n")
    assert [t.isoformat() for (t,) in times] == ["2013-02-08T12:00:00", "2013-02-09T04:30:00"]
    assert "UTC" in profile.columns[1].note


# ---------------------------------------------------------------------------
# What the answer may not leave out
# ---------------------------------------------------------------------------

def test_the_numbers_before_and_after(scan):
    a, b = scan.summary["value_a"], scan.summary["value_b"]
    days = "on 8 and 9 February"
    gaps = lambda text: missing_parts(result(text), PLAN, {"t1": scan}, with_definition(CONTEXT, CANCELLED))
    assert "before" in gaps(f"Cancellations nearly doubled, mostly {days}.")[0].problem
    assert gaps(f"Cancelled trips rose from {a} to {b}, mostly {days}.") == []
    share_a, share_b = scan.summary["share_of_all_a_pct"], scan.summary["share_of_all_b_pct"]
    assert gaps(f"The share of cancelled trips rose from {share_a}% to {share_b}%, mostly {days}.") == []


def test_every_unusual_day_is_named(scan):
    a, b = scan.summary["value_a"], scan.summary["value_b"]
    assert [d["day"] for d in scan.summary["unusual_days"][:2]] == ["2025-02-08", "2025-02-09"]   # a weekend is not skipped
    gaps = lambda text: missing_parts(result(f"Cancelled trips rose from {a} to {b}. {text}"), PLAN, {"t1": scan},
                                      with_definition(CONTEXT, CANCELLED))
    note = gaps("Most of it was on 9 February.")[0].note
    assert "8 Feb 2025: 90" in note and "9 Feb 2025: 60" in note
    assert gaps("Most of it was on February 8-9.") == []


@pytest.mark.parametrize("text, days", [
    ("8 and 9 February", {(2, 8), (2, 9)}), ("24 to 26 November 2017", {(11, 24), (11, 25), (11, 26)}), ("Feb 8th", {(2, 8)}),
    ("on 2013-02-09", {(2, 9)}), ("in February 2013", set()), ("rose in May 1,200 times", set())])
def test_days_in_words(text, days):
    assert days_named(text) == days


def test_a_slowdown_everywhere_points_outside():
    event = {"date_column": "trips.arrived", "from": "2025-02-08", "to": "2025-02-12", "rows": 40, "typical": 500, "explained_pct": 90,
             "stages": [{}, {"value_b": 300, "share_b_pct": 60.0, "share_a_pct": 5.0}, {}], "cut_at": ["2025-01-08", "2025-02-08"]}
    group = {"factor": "harbour", "group": "North", "explained_pct": 50, "beyond_size_pct": 2}
    make = lambda e, g: {"t1": ToolResult(tool="find_causes", args=SCAN, rows=[g], summary={"unusual_on_other_dates": [e]})}
    gaps = lambda text, e=event, g=group: missing_parts(result(text), PLAN, make(e, g), CONTEXT)
    assert "likely" in gaps("Arrivals stopped on 8 February.")[0].note
    assert gaps("Arrivals stopped on 8 February, which likely points to a disruption outside the company.") == []
    assert gaps("Arrivals stopped.", g={**group, "beyond_size_pct": 70}) == []   # one group explains it
    assert gaps("Arrivals doubled.", e={**event, "rows": 900}) == []             # busier, not slower


def test_a_gap_between_groups_has_to_be_tested():
    plan = AnalysisPlan(question="Do some harbours cancel more?", question_type="comparison", checks=["is_it_real"], steps=[])
    assert "not tested" in missing_parts(result("North cancels most."), plan, {}, CONTEXT)[0].note
    tested = {"t1": ToolResult(tool="check_groups", args={})}
    assert missing_parts(result("No clear difference."), plan, tested, CONTEXT) == []


def test_what_stays_missing_becomes_a_data_note(ferries):
    vague = {"answer": "A storm.", "caveats": [], "not_established": [], "next_questions": [], "findings": []}
    llm = FakeLLM(turns=[[tool("find_causes", SCAN)], [tool(SUBMIT, vague)], [tool(SUBMIT, vague)]])
    run = run_analysis("Why?", PLAN, with_definition(CONTEXT, CANCELLED), llm, "fake", ferries)
    assert "leaves out" in llm.chat_requests[2]["messages"][-1]["content"][0]["content"]
    assert run.stopped == "submitted" and run.result.caveats[0] == '"Cancelled" is counted as: trips that never left.'
    assert any("went from" in c for c in run.result.caveats) and any("8 Feb 2025" in c for c in run.result.caveats)


# ---------------------------------------------------------------------------
# A gap between groups
# ---------------------------------------------------------------------------

def test_the_group_tests_match_known_values():
    assert stats.chi_square_p(7.815, 3) == pytest.approx(0.05, abs=1e-4) and stats.chi_square_p(30, 3) == pytest.approx(1.38e-6, rel=0.01)
    two = stats.averages_test([(1.0, 2.0, 30), (2.0, 4.0, 25)])
    assert two["p_value"] == pytest.approx(stats.welch_from_summary(1.0, 2.0, 30, 2.0, 4.0, 25)["p_value"])
    assert stats.rates_test([(20, 100), (22, 100), (19, 100)])["verdict"].startswith("could be noise")


def test_check_groups(ferries):
    harbours = "SELECT harbour, CASE WHEN left_at = 'NA' THEN 1 ELSE 0 END AS cancelled FROM trips"
    r = run_tool("check_groups", {"sql": harbours, "unit": "trips", "measure": "cancelled"}, CONTEXT, ferries)
    assert r.summary["units"] == 5900 and "could be noise" in r.summary["verdict"] and "no best or worst" in r.note
    r = run_tool("check_groups", {"sql": "SELECT harbour, trip FROM trips WHERE harbour = 'North' OR trip < 20", "unit": "trips",
                                  "measure": "trip number"}, CONTEXT, ferries)
    assert r.summary["significant"] and r.summary["highest"] == "North" and "average" in r.columns
    r = run_tool("check_groups", {"sql": "SELECT harbour FROM trips", "unit": "trips", "measure": "x"}, CONTEXT, ferries)
    assert "exactly two columns" in r.error


# ---------------------------------------------------------------------------
# What the key word means
# ---------------------------------------------------------------------------

ANSWERS = [WAYS, {"choice": 1, "reason": "They never left."}, PLAN.model_dump(), {"causes": []}]


def test_the_key_word_is_settled_before_the_plan(ferries):
    llm = FakeLLM(answers=list(ANSWERS), defines=True)
    plan = propose_plan("Why were more trips cancelled?", CONTEXT, llm, "fake", ferries)
    assert llm.stages == ["definition", "definition_choice", "analysis_plan", "possible_causes"]
    assert "Most common: 08:00, NA" in llm.prompts[0]           # Claude sees how the data writes 'did not leave'
    assert "Counts 2,950" in llm.prompts[1]                    # code counted every way
    assert "cancelled_trips" in llm.prompts[2]                 # the plan is written with the new metric
    assert plan.definition.choice == 1 and "Cancelled trips went from" in plan.facts[0]
    assert "The total, trips, moved" in plan.facts[1]
    assert CONTEXT.metric("cancelled_trips") is None           # only this analysis has it


def test_a_way_that_does_not_run_is_dropped(ferries):
    broken = {"word": "cancelled", "ways": [{**WAYS["ways"][0], "condition": "nope = 1"}, WAYS["ways"][1]]}
    llm = FakeLLM(answers=[broken, broken, {"choice": 0, "reason": "Neither."}, {**PLAN.model_dump(), "metric": "trip_count"},
                           {"causes": []}], defines=True)
    plan = propose_plan("Why?", CONTEXT, llm, "fake", ferries)
    assert "nope" in llm.prompts[1] and len(plan.definition.ways) == 1
    assert metric_for(plan.definition, CONTEXT) is None and definition_note(plan.definition) == ""


def test_no_word_to_settle_costs_one_small_call(ferries):
    llm = FakeLLM(answers=[{"word": ""}, {**PLAN.model_dump(), "metric": "trip_count"}, {"causes": []}], defines=True)
    assert propose_plan("Why?", CONTEXT, llm, "fake", ferries).definition == Definition()


def test_a_word_one_row_cannot_tell(ferries):
    by_query = Definition(word="busy", choice=1, ways=[{"meaning": "Days with many trips", "table": "trips", "miscounts": "",
                                                       "sql": "SELECT day FROM trips GROUP BY day HAVING COUNT(*) > 50"}])
    plan = PLAN.model_copy(update={"definition": by_query, "question_type": "snapshot"})
    measure_again(plan, CONTEXT, ferries)
    assert by_query.ways[0].rows == 59 and plan.metric == ""   # the metric went with the other definition


# ---------------------------------------------------------------------------
# Asking the same question again
# ---------------------------------------------------------------------------

@pytest.fixture
def state(ferries, tmp_path, monkeypatch):
    monkeypatch.setattr("config.RUNS_DIR", tmp_path)
    return orchestrator.RunState(logger=RunLogger(), db_path=ferries, profiles=ingestion.profile_all(ferries))


def test_what_you_approve_is_offered_next_time(state):
    orchestrator.approve_semantics(state, CONTEXT, CONTEXT)
    state.question = "Why were more trips cancelled?"
    orchestrator.approve_plan(state, PLAN, PLAN.model_copy(update={"facts": ["old numbers"]}))
    assert approved.saved_definitions(state.profiles) == CONTEXT
    orchestrator.use_saved_semantics(state)
    orchestrator.use_saved_plan(state, "why were more trips  cancelled")   # capitals, spaces and '?' don't matter
    assert state.plan.definition.choice == 1 and "went from" in state.plan.facts[0] and not state.plan_approved
    assert approved.saved_plan(state.profiles, state.context, "Another question") is None


def test_a_plan_is_not_offered_with_other_definitions(state):
    orchestrator.approve_semantics(state, CONTEXT, CONTEXT)
    state.question = "Why?"
    orchestrator.approve_plan(state, PLAN, PLAN)
    other = CONTEXT.model_copy(update={"domain_summary": "Something else."})
    assert approved.saved_plan(state.profiles, other, "Why?") is None


def test_nothing_is_kept_when_nobody_looked(state):
    orchestrator.approve_semantics(state, CONTEXT, CONTEXT, auto=True)
    state.question = "Why?"
    orchestrator.approve_plan(state, PLAN, PLAN, auto=True)
    assert approved.saved_definitions(state.profiles) is None


def test_another_way_to_count_measures_the_change_again(state):
    orchestrator.approve_semantics(state, CONTEXT, CONTEXT)
    mine = PLAN.model_copy(update={"definition": CANCELLED.model_copy(update={"choice": 2})})
    orchestrator.approve_plan(state, PLAN, mine)
    assert "1,550" in state.plan.facts[0] and "1,400" in state.plan.facts[0]
