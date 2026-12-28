"""
agents/definition_agent.py: what does "cancelled" mean in this data? Settled before the plan is written.

Many questions rest on a word that is no column: cancelled, active, loyal. The first round of the evals showed what
happens when nobody settles it. Asked which customers cancel most, the app compared failed payments, because that was
the nearest metric it had. Every number was right, and it answered another question.

  1. Claude names the word, if there is one, and two or three ways to measure it, each with who it would count by
     mistake. Often there is no such word, and the step ends here.
  2. Code runs every way on the data and counts. One that doesn't run is dropped.
  3. Claude picks one, seeing the counts.

You see all of them at checkpoint 3 and can pick another. The way that is used becomes a metric for this one
analysis, so every tool can work with it, and code writes it in the data notes. If this step fails, the plan still stands.

Analogy: before counting "regulars", a cafe owner decides whether that means every week or every month, and says so.
"""

import re

from core import database
from core.llm import LLMError, load_prompt
from schemas.analysis import Definition, WayChosen, WaysToMeasure, WayToMeasure
from schemas.context import DatasetContext, MetricDef
from tools.base import ToolError, q, resolve_table, run_query

STAGE = "definition"


def slug(word: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", word.lower()).strip("_") or "defined"


def metric_for(definition: Definition, context: DatasetContext) -> MetricDef | None:
    """The chosen way as a metric for this analysis. None when it can't be told from one row, or nothing was chosen."""
    way = definition.chosen
    if way is None or not way.condition:
        return None
    name = "_".join(dict.fromkeys(f"{slug(definition.word)}_{way.table}".split("_")))   # cancelled flights of flights: once
    if context.metric(name):
        name += "_as_defined"
    return MetricDef(name=name, description=f"{way.meaning.rstrip('.')}.", table=way.table, expression="COUNT(*)",
                     filter=way.condition, unit="count", additive=True)


def with_definition(context: DatasetContext, definition: Definition) -> DatasetContext:
    """The semantic layer one analysis uses: the approved one, plus the metric for the word of its question."""
    metric = metric_for(definition, context)
    return context.defining(metric) if metric else context


def used_context(state) -> DatasetContext:
    """The semantic layer the current analysis used. For the reports, which show its results."""
    return with_definition(state.context, state.analysis.plan.definition)


def definition_text(definition: Definition, context: DatasetContext) -> str:
    """What the plan and the agent are told. '' when no word was settled."""
    way, metric = definition.chosen, metric_for(definition, context)
    if way is None:
        return ""
    text = f"'{definition.word}' is settled for this analysis: {way.meaning.rstrip('.')}. "
    text += (f"Use the metric {metric.name} for it (in SQL: {way.condition}, on {way.table}). Say what share of all {way.table} it "
             "is, not only how many." if metric else
             f"One row can't tell this by itself, so no metric measures it. This query lists them, one row each; build on it in "
             f"check_groups and run_sql, and use nothing else as a stand-in:\n{way.sql}")
    return text + (f"\nKnown limit: {way.miscounts}" if way.miscounts else "")


def definition_note(definition: Definition) -> str:
    """The data note, written by code, so a reader knows what was counted."""
    way = definition.chosen
    if way is None:
        return ""
    meaning = way.meaning.rstrip(".")
    return f"\"{definition.word[:1].upper()}{definition.word[1:]}\" is counted as: {meaning[:1].lower()}{meaning[1:]}."


def columns_as_text(context: DatasetContext, db_path) -> str:
    """Every column with its type and most common values: how the data writes 'no departure' (empty, 'NA') decides a condition."""
    about = {(c.table, c.column): c.description for c in context.columns}
    lines = []
    with database.get_reader(db_path) as con:
        for t in context.tables:
            source = resolve_table(con, t.table)
            lines.append(f"{t.table} ({t.grain}):")
            for name, kind, *_ in con.execute(f"DESCRIBE {source}").fetchall():
                common = con.execute(f"SELECT {q(name)}, COUNT(*) AS n FROM {source} GROUP BY 1 ORDER BY n DESC, 1 LIMIT 4").fetchall()
                shown = ", ".join("(empty)" if v is None else str(v)[:30] for v, _ in common)
                lines.append(f"- {name} {kind}: {about.get((t.table, name), '')} Most common: {shown}")
    return "\n".join(lines)


def count_way(con, way: WayToMeasure, context: DatasetContext) -> str:
    """Fill in way.rows. Returns what went wrong, or ''."""
    if context.table(way.table) is None:
        return f"There is no table '{way.table}'."
    if not (way.condition.strip() or way.sql.strip()):
        return "It has neither a condition nor a query."
    try:
        source = resolve_table(con, way.table)
        sql = (f"SELECT COUNT(*) AS n FROM {source} WHERE {way.condition}" if way.condition.strip() else
               f"SELECT COUNT(*) AS n FROM ({way.sql.strip().rstrip(';')}) AS counted")
        _, rows, _ = run_query(con, sql)
    except ToolError as e:
        return str(e)
    way.rows = rows[0]["n"]
    return ""


def count_all(found: WaysToMeasure, context: DatasetContext, db_path) -> list[str]:
    """Count every way, keep those that run, and return the problems of the others."""
    problems, kept = [], []
    with database.get_reader(db_path) as con:
        for way in found.ways[:3]:
            if way.condition.strip():
                way.sql = ""
            problem = count_way(con, way, context)
            if problem:
                problems.append(f"'{way.meaning}': {problem}")
            else:
                kept.append(way)
    found.ways = kept
    return problems


def settle_definition(question: str, context: DatasetContext, context_text: str, llm, model: str, db_path=None,
                      feedback: str = "", logger=None) -> Definition:
    """The word of the question that needs a definition, with the ways to measure it counted and one chosen. Often empty."""
    log = logger.log if logger else (lambda *a, **k: None)
    prompt = f"Question: {question}\n\n## Business context\n{context_text}\n\n## All columns\n{columns_as_text(context, db_path)}"
    if feedback:
        prompt += f"\n\nThe reviewer gave this feedback on an earlier plan. Follow it:\n{feedback}"
    ask = lambda text: llm.ask(stage=STAGE, system=load_prompt("definition"), prompt=text, output_schema=WaysToMeasure, model=model)
    try:
        found = ask(prompt)
        if not found.word.strip() or not found.ways:
            return Definition()
        problems = count_all(found, context, db_path)
        if problems and len(found.ways) < 2:
            again = ask(prompt + "\n\n---\nCode tried your ways and some don't run:\n" + "\n".join(f"- {p}" for p in problems)
                        + "\nGive all the ways again, corrected.")
            problems += count_all(again, context, db_path)
            found.ways = again.ways or found.ways
        if not found.ways:
            log("definition_failed", word=found.word, problems=problems)
            return Definition()
        listed = "\n".join(f"{n}. {w.meaning} Counts {w.rows:,} (of {w.table}). By mistake or missed: {w.miscounts}"
                           for n, w in enumerate(found.ways, start=1))
        picked = llm.ask(stage="definition_choice", system=load_prompt("definition_choice"), output_schema=WayChosen, model=model,
                         prompt=f"Question: {question}\n\nThe word: {found.word}\n\nBusiness: {context.domain_summary}\n\n"
                                f"Ways to measure it:\n{listed}")
    except LLMError as e:   # a plan without this step is still a plan
        log("definition_failed", problem=str(e))
        return Definition()
    choice = picked.choice if 0 <= picked.choice <= len(found.ways) else 0
    definition = Definition(word=found.word.strip(), ways=found.ways, choice=choice, reason=picked.reason)
    log("definition_settled", definition=definition.model_dump(), problems=problems)
    return definition
