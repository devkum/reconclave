"""
agents/cause_agent.py: what could be behind the change? Claude suggests, code checks.

Runs right after the plan of a "why" question, in this order:

  1. Code measures the change: its size next to the usual move, unusual days, what else moved. If the plan names
     something code can't measure ("late orders" is a part of a metric, not a metric), Claude corrects it once.
  2. Claude reads those facts and lists causes worth testing, each with what the data would show
     if it were true.
  3. Code checks the list (core/causes.py) and sends it back once if something is wrong.

You edit the list at checkpoint 3. If this step fails, the plan still stands: the scan for causes
in the plan doesn't need a list. If the change can't be measured, the plan says so instead of hiding it.

Analogy: a good doctor looks at the temperature and the blood pressure before naming what it
could be, and then orders a test for each suspicion.
"""

import duckdb

from core import database
from core.causes import check_causes, fact_lines, plain
from core.llm import LLMError, load_prompt
from schemas.analysis import AnalysisPlan, PlanTarget, PossibleCauses
from schemas.context import DatasetContext
from tools.base import ToolError
from tools.cause_tools import change_facts


NO_TARGET = "The plan doesn't say which metric changed, or between which two periods."
NO_METRIC = "None of the approved metrics measures what this question asks. You can add one at checkpoint 1."


def measure_change(plan: AnalysisPlan, context: DatasetContext, db_path=None) -> tuple[list[str], str]:
    """(the facts about the change in the plan as sentences, why code could not measure it). One of the two is empty."""
    if not (plan.metric and plan.period_a and plan.period_b):
        return [], NO_TARGET
    try:
        with database.get_reader(db_path) as con:
            return fact_lines(change_facts(con, context.dated_by(plan.date_column), plan.metric, plan.period_a,
                                           plan.period_b, plan.filters), context), ""
    except (ToolError, duckdb.Error) as e:
        return [], str(e)


def measure_or_correct(plan: AnalysisPlan, context: DatasetContext, context_text: str, llm, model: str, db_path=None,
                       logger=None) -> None:
    """
    Fill in plan.facts. When the plan names something code can't measure, Claude gets the reason and corrects the metric,
    the part or the periods, once. What still can't be measured is said in plan.facts_problem, for the reviewer to see.
    """
    log = logger.log if logger else (lambda *a, **k: None)
    plan.facts, problem = measure_change(plan, context, db_path)
    if problem:
        log("change_facts_failed", problem=problem)
        named = PlanTarget(**{k: getattr(plan, k) for k in PlanTarget.model_fields})
        try:
            fixed = llm.ask(stage="plan_target", system=load_prompt("plan_target"), output_schema=PlanTarget, model=model, prompt=(
                f"Question: {plan.question}\n\n## The plan says\n{named.model_dump_json()}\n\n## Why code could not measure it\n"
                f"{problem}\n\n## Business context\n{context_text}"))
        except LLMError as e:
            log("plan_target_failed", problem=str(e))
        else:
            for k, v in fixed.model_dump().items():
                setattr(plan, k, v.strip())
            plan.facts, problem = measure_change(plan, context, db_path) if plan.metric else ([], NO_METRIC)
            log("plan_target_corrected", before=named.model_dump(), after=fixed.model_dump(), problem=problem)
    plan.facts_problem = plain(problem, context)
    if context.metric(plan.metric) is None:   # a name nothing knows would mislead every later step
        plan.metric = plan.part = ""


def propose_causes(plan: AnalysisPlan, context: DatasetContext, context_text: str, llm, model: str, db_path=None,
                   feedback: str = "", logger=None) -> None:
    """Fill in plan.facts and plan.possible_causes. One call each, and one more where code finds a problem."""
    measure_or_correct(plan, context, context_text, llm, model, db_path, logger)
    date = f"\nRows are put in months by {plan.date_column}. This is settled." if plan.date_column else ""
    prompt = (f"Question: {plan.question}{date}\n\n## Facts measured by code\n"
              + ("\n".join(f"- {f}" for f in plan.facts) or f"(none: the change could not be measured. {plan.facts_problem})")
              + f"\n\n## Business context\n{context_text}")
    if feedback:
        prompt += f"\n\nThe reviewer gave this feedback on an earlier plan. Follow it:\n{feedback}"

    ask = lambda text: llm.ask(stage="possible_causes", system=load_prompt("possible_causes"), prompt=text,
                               output_schema=PossibleCauses, model=model).causes
    try:
        kept, problems, dropped = check_causes(ask(prompt), plan, context)
        if problems:
            retry = (prompt + "\n\n---\nCode checked your previous list and found these problems:\n"
                     + "\n".join(f"- {p}" for p in problems) + "\nWrite the whole list again without them.")
            again, problems, more = check_causes(ask(retry), plan, context)
            kept, dropped = again or kept, dropped + more
    except LLMError as e:   # no list is a pity, not a reason to lose the plan
        if logger:
            logger.log("causes_failed", problem=str(e))
        return
    plan.possible_causes = kept
    if logger:
        logger.log("causes_proposed", facts=plan.facts, causes=[c.model_dump() for c in kept], left_out=dropped, problems=problems)
