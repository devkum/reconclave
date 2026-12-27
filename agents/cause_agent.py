"""
agents/cause_agent.py: what could be behind the change? Claude suggests, code checks.

Runs right after the plan of a "why" question, in this order:

  1. Code measures the change: its size next to the usual move, unusual days, what else moved.
  2. Claude reads those facts and lists causes worth testing, each with what the data would show
     if it were true.
  3. Code checks the list (core/causes.py) and sends it back once if something is wrong.

You edit the list at checkpoint 3. If this step fails, the plan still stands: the scan for causes
in the plan doesn't need a list.

Analogy: a good doctor looks at the temperature and the blood pressure before naming what it
could be, and then orders a test for each suspicion.
"""

import duckdb

from core import database
from core.causes import check_causes, fact_lines
from core.llm import LLMError, load_prompt
from schemas.analysis import AnalysisPlan, PossibleCauses
from schemas.context import DatasetContext
from tools.base import ToolError
from tools.cause_tools import change_facts


def measure_change(plan: AnalysisPlan, context: DatasetContext, db_path=None, logger=None) -> list[str]:
    """The facts about the change in the plan, as sentences. Empty when the plan names no metric or period code can use."""
    if not (plan.metric and plan.period_a and plan.period_b):
        return []
    try:
        with database.get_reader(db_path) as con:
            return fact_lines(change_facts(con, context.dated_by(plan.date_column), plan.metric, plan.period_a,
                                           plan.period_b), context)
    except (ToolError, duckdb.Error) as e:
        if logger:
            logger.log("change_facts_failed", problem=str(e))
        return []


def propose_causes(plan: AnalysisPlan, context: DatasetContext, context_text: str, llm, model: str, db_path=None,
                   feedback: str = "", logger=None) -> None:
    """Fill in plan.facts and plan.possible_causes. One call, and one more if code finds a problem."""
    plan.facts = measure_change(plan, context, db_path, logger)
    date = f"\nRows are put in months by {plan.date_column}. This is settled." if plan.date_column else ""
    prompt = (f"Question: {plan.question}{date}\n\n## Facts measured by code\n"
              + ("\n".join(f"- {f}" for f in plan.facts) or "(none: the change could not be measured yet)")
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
