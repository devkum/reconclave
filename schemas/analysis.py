"""
schemas/analysis.py: the agreed shapes for the analytics agent.

  AnalysisPlan    the 3-6 steps Claude intends to take for your question.
                  You review and edit it at checkpoint 3 before any tool runs,
                  and can add your own instructions in analyst_notes (things
                  you know from the business that Claude doesn't).
  AnalysisResult  what Claude hands in at the end through the submit_findings
                  tool: a direct answer, findings, caveats, and what the data
                  can't tell us.
  Finding         one finding. Every number in it is listed in `numbers` with
                  the id of the tool call (t1, t2, ...) that produced it, so code
                  can check the number really is in that result.

A number that is a simple calculation on results (a difference, a share) carries that
calculation too, so code can repeat it and the app can show it: 193 - 107 = 86.

The Field descriptions are sent to Claude as part of the schema, so they are
also instructions.
"""

from typing import Literal

from pydantic import BaseModel, Field

Confidence = Literal["established", "likely", "not_established"]

# What kind of question it is decides how the answer is explained and charted.
#   driver      why did X change?        -> a bridge (waterfall) from old to new, the main driver, its cause
#   comparison  how do A, B, C compare?  -> a ranking (sorted bars)
#   trend       how has X moved?         -> a line with its turning point called out
#   snapshot    what does X look like?   -> the biggest parts and their shares
QuestionType = Literal["driver", "comparison", "trend", "snapshot"]
QUESTION_TYPES = {
    "driver": "Why did something change? (bridge chart, main driver, cause)",
    "comparison": "How do groups compare? (ranking)",
    "trend": "How has something moved over time? (line, turning points)",
    "snapshot": "What does something look like now? (biggest parts)",
}


# The statistical lens. Which checks the analysis runs, chosen at the plan step by question type,
# so statistics answer the question instead of fishing for something "significant".
Check = Literal["is_it_real", "calendar", "mix_vs_rate", "outliers", "expected_range", "unusual_points",
                "distribution", "concentration", "correlation", "cohorts", "active_users", "funnel"]
CHECKS = {
    "is_it_real": "Is the change bigger than normal random variation? (check_change)",
    "calendar": "How much is just the calendar: 31 vs 30 days, weekdays? (calendar_check)",
    "mix_vs_rate": "Did an average move because the mix of groups shifted? (mix_vs_rate)",
    "outliers": "Does the answer hold without a few extreme values? (outlier_effect)",
    "expected_range": "Is the value outside its normal range? (expected_range)",
    "unusual_points": "Which days or weeks stand out? (unusual_points)",
    "distribution": "What does the spread look like; is the median fairer than the average? (distribution)",
    "concentration": "How few segments make most of the total? (pareto)",
    "correlation": "Do two metrics move together? Never proof of cause. (correlation)",
    "cohorts": "Do customers who started at different times stay at different rates? (retention_cohort)",
    "active_users": "How many active users or accounts, new vs returning? (active_users)",
    "funnel": "Where do people drop out between steps? (funnel)",
}


class PlanStep(BaseModel):
    step: str = Field(description="One sentence: what this step finds out, e.g. 'Size the revenue change, November vs October'.")
    tool: str = Field(default="", description="The tool you expect to use for it, from the tool list.")


class PossibleCause(BaseModel):
    cause: str = Field(description=(
        "What happened in the business and how it moves this number, at most 12 words, in plain words. Why, not where."))
    expect: str = Field(default="", description=(
        "What the data shows if this is true, at most 15 words: the group that changed and its effect on the number."))
    test: str = Field(default="", description=(
        "How to check it, at most 15 words, in plain words. If the data can't, what is missing."))
    columns: list[str] = Field(default_factory=list, description=(
        "The metrics and table.column names the test needs, exactly as in the business context."))
    testable: bool = Field(default=True, description="False only when this data has no column that could test it.")


class PossibleCauses(BaseModel):
    causes: list[PossibleCause] = Field(description="The causes worth testing, most likely first. At most five.")


METRIC_HELP = ("Only for driver questions: the metric that changed, copied exactly from the metric list. A part of a metric has no "
               "name of its own: for late orders, give the metric that counts orders and put the rest in part.")
PART_HELP = ("Only when the question is about one part of the metric: that part as 'column = value', e.g. 'delivery_result = Late' "
             "for late orders. A dimension or status column of the business context. Empty for the whole metric.")
PERIOD_HELP = "Only for driver questions: the {} period, 'YYYY-MM' or 'YYYY-MM-DD..YYYY-MM-DD'."


class PlanTarget(BaseModel):
    """What a "why" question is about, so code can measure it: which metric, which part of it, which two periods."""

    metric: str = Field(default="", description=METRIC_HELP + " Empty if no metric in the list measures it.")
    part: str = Field(default="", description=PART_HELP)
    period_a: str = Field(default="", description=PERIOD_HELP.format("earlier"))
    period_b: str = Field(default="", description=PERIOD_HELP.format("later"))


class AnalysisPlan(BaseModel):
    question: str = Field(description="The question restated precisely: which metric, which periods, what is compared.")
    question_type: QuestionType = Field(default="driver", description=(
        "driver: why did something change. comparison: how do groups compare. "
        "trend: how has something moved over time. snapshot: what does something look like now."))
    date_column: str = Field(default="", description=(
        "The date that decides which month a row belongs to, as table.column, when the question implies one ('by "
        "purchase date', 'orders placed in', 'shipped in') or when the metric's own date would measure something else "
        "than the question asks. Must be a timestamp column in the business context. Empty: each table's own date."))
    possible_causes: list[PossibleCause] = Field(default_factory=list, description=(
        "Leave this empty: it is filled in a separate step."))
    metric: str = Field(default="", description=METRIC_HELP)
    part: str = Field(default="", description=PART_HELP)
    period_a: str = Field(default="", description=PERIOD_HELP.format("earlier"))
    period_b: str = Field(default="", description=PERIOD_HELP.format("later"))
    facts: list[str] = Field(default_factory=list, description="Leave this empty: code fills it in.")
    facts_problem: str = Field(default="", description="Leave this empty: code fills it in.")
    steps: list[PlanStep] = Field(description="3 to 6 steps in the order you will take them.")
    checks: list[Check] = Field(default_factory=list, description=(
        "The statistical checks this question needs, at most 3, chosen by question type (see the instructions). "
        "Each one is run on the main change or the main driver only, never on everything."))
    analyst_notes: str = Field(default="", description="Leave this empty: the human reviewer fills it in.")

    @property
    def filters(self) -> dict | None:
        """The part as the tools take it: 'delivery_result = Late' -> {"delivery_result": "Late"}. None for the whole metric."""
        column, _, value = (x.strip().strip("'\"`") for x in self.part.partition("="))
        return {column: value} if column else None


# The five simple calculations a number may come from. Claude names the calculation and its inputs;
# code checks the inputs against the tool results and does the arithmetic itself (core/provenance.py).
Operation = Literal["difference", "percent_change", "share", "ratio", "sum"]
CALCULATED = "calculated"   # evidence for an input that is itself a calculated number listed earlier


class CalcInput(BaseModel):
    value: float = Field(description="The input number exactly as it appears in the tool result.")
    evidence: str = Field(description=(
        "The id of the tool call whose result contains this input, e.g. 't3'. Write 'calculated' if it is a "
        "calculated number listed earlier in the same numbers list."))


class Calculation(BaseModel):
    operation: Operation = Field(description=(
        "difference: first minus second. percent_change: from first to second, in %. share: first as a % of second. "
        "ratio: first divided by second. sum: all inputs added up."))
    inputs: list[CalcInput] = Field(min_length=2, max_length=12, description=(
        "The inputs in order: exactly two, or two or more for sum."))


class NumberRef(BaseModel):
    value: float = Field(description="The number as it appears in the tool result (you may round it slightly).")
    label: str = Field(description="What the number is, e.g. 'Pune revenue change, Nov vs Oct (currency)'.")
    evidence: str = Field(description=(
        "The id of the tool call whose result contains this number, e.g. 't3'. For a calculated number, the id "
        "of the tool call its first input comes from."))
    calculation: Calculation | None = Field(default=None, description=(
        "Only when no tool result contains the number itself: the one simple calculation that gives it. Code "
        "repeats the calculation and rejects the number if it does not match."))

    @property
    def sources(self) -> list[str]:
        """Every tool call this number rests on: its own evidence, plus its calculation's inputs."""
        ids = [self.evidence] + [i.evidence for i in (self.calculation.inputs if self.calculation else [])]
        return [i for i in dict.fromkeys(ids) if i != CALCULATED]


class Finding(BaseModel):
    headline: str = Field(description=(
        "The conclusion in one sentence of at most 15 words that a manager can repeat: the 'so what', not a "
        "description of a table. Third person, never 'I' or 'we'."))
    detail: str = Field(description=(
        "One or two short sentences, at most 30 words in total: the mechanism or cause, or what it means. Do not "
        "restate the table; add what it cannot show."))
    numbers: list[NumberRef] = Field(description="Every number used in the headline and detail, with its evidence.")
    confidence: Confidence = Field(description=(
        "established: the tool results show it directly. "
        "likely: consistent with the results, but another explanation is possible. "
        "not_established: the data cannot show it either way."
    ))
    next_check: str = Field(default="", description=(
        "For likely or not_established findings: the one specific check that would settle it, in one "
        "sentence of at most 20 words, e.g. 'Ask the delivery"
        " team whether DP03 changed its service in late October'. Empty if established."))


CauseResult = Literal["supported", "minor", "not_measured", "ruled_out", "cant_tell"]


class CauseVerdict(BaseModel):
    """What became of one possible cause."""

    number: int = Field(description="Its number in the plan's list of possible causes; 0 for one found along the way.")
    cause: str = Field(description="The cause in a few words.")
    verdict: CauseResult = Field(description=(
        "supported: it happened AND a result shows it explains a fair part of the change. minor: it happened but explains "
        "little of the change. not_measured: it happened, but no result says how much it explains. ruled_out: it did not "
        "happen, or the number moved the same without it. cant_tell: this data can't show it."))
    group: str = Field(default="", description=(
        "What stands for this cause in the results, so code can look up how much it explains. A group as 'column = value' "
        "('delivery_result = Late'), 'unusual_days' for the days find_causes returned, 'under_way' for an event in "
        "unusual_on_other_dates that hit what was on its way, a dimension's name for a shift in "
        "mix measured by mix_vs_rate, or a component of decompose_metric. It must be the cause itself, not something that happened at the same "
        "time: 'unusual_days' stands for a sales peak, not for new buyers. Empty if nothing stands for it."))
    reason: str = Field(description="Why, in one short sentence of at most 20 words, without numbers.")
    evidence: list[str] = Field(default_factory=list, description="The ids of the tool results that show it, e.g. ['t3'].")
    explains_pct: float | None = Field(default=None, description="Leave this empty: code looks it up.")
    only_its_size: bool = Field(default=False, description="Leave this out: code works it out.")
    measured_on: str = Field(default="", description="Leave this out: code fills it in.")


class AnalysisResult(BaseModel):
    answer: str = Field(description="One or two sentences, at most 40 words in total, that answer the question directly.")
    findings: list[Finding] = Field(description="The findings, most important first.")
    caveats: list[str] = Field(description=(
        "Data notes, at most four, each one short sentence: what limits the conclusions (most important first: "
        "data gaps, small samples, cleaning choices,"
        " a check that could not be run). Third person, e.g. 'Order counts by partner are not in the data.'"))
    not_established: list[str] = Field(description=(
        "Parts of the question the data cannot answer, why, and what data would answer them. Say plainly that the "
        "data cannot show it rather than guess."
    ))
    next_questions: list[str] = Field(description="Up to three follow-up questions worth investigating.")
    unanswered: list[str] = Field(default_factory=list, description=(
        "Plan steps or analyst instructions you did not get to, for example because you ran out of tool calls. "
        "Copy their wording. Leave empty if you covered everything."
    ))
    causes: list[CauseVerdict] = Field(default_factory=list, description=(
        "For driver questions: a verdict on every possible cause in the approved plan, plus any other cause you found."))
    other_numbers: list[NumberRef] = Field(default_factory=list, description=(
        "Every number written in answer, caveats or not_established that is not already listed in a finding, "
        "with its evidence."))


class ProvenanceIssue(BaseModel):
    """A number that code could not trace back to a tool result (or a writing problem)."""

    finding: int          # 1-based finding number; 0 = the answer or the data notes
    value: float | str
    evidence: str
    problem: str
    severity: Literal["error", "warning"] = "error"
    # double_count: the same account is counted more than once. unconfirmed_total: code could not rule that out.
    # parts_mismatch, mixed_dates, unexplained: the pieces of a finding don't fit together (core/consistency.py).
    # wrong_ranking: it says a group moved most, and another moved more (core/claims.py).
    kind: Literal["trace", "double_count", "unconfirmed_total", "parts_mismatch", "mixed_dates", "unexplained",
                  "wrong_ranking"] = "trace"
