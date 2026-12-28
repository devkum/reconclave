"""
agents/analytics_agent.py: the analytics agent.

Two parts:

  propose_plan()  Claude reads your question and the semantic layer and
                  proposes 3-6 steps. A "why" question also gets a list of
                  possible causes to test (agents/cause_agent.py). You review and edit them at
                  checkpoint 3 before any tool runs.

  run_analysis()  the agent LOOP. Unlike the other agents (one call each), here
                  Claude decides what to do next, many times:

                    1. Send Claude the instructions, the semantic layer, the
                       question, the approved plan and the list of tools.
                    2. Claude replies with a tool request ("breakdown_by revenue
                       by city, Oct vs Nov").
                    3. CODE runs the tool (read-only, through the SQL guard) and
                       sends back the result, trimmed, with an id like t3.
                    4. Repeat until Claude calls submit_findings, or a limit is hit.
                    5. Code checks every number in the findings against the
                       cited tool result (core/provenance.py). Claude gets a
                       separate chance to fix each kind of problem: the format,
                       the numbers, the writing style.

                  Analogy: a junior analyst at a desk with a fixed set of
                  approved reports they can run. They choose which report to
                  run next; they can't type numbers in themselves.

Limits that keep it safe and cheap (all in config.py):
  step cap           about 2 tool calls per plan step and per analyst
                     instruction, plus 3 spare, never more than MAX_TOOL_CALLS (30).
                     Retries that only fix a table's headers are free.
                     When it is hit, Continue adds more calls to the same conversation.
  RUN_BUDGET_USD     budget cap: Claude is told to wrap up at 80%, stopped at 100%
  prompt caching     the repeated start of the conversation is billed at a fraction
  result_for_ai()    each tool result is trimmed before Claude reads it
"""

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

import config
from agents.cause_agent import measure_change, propose_causes
from agents.definition_agent import count_way, definition_note, definition_text, settle_definition, with_definition
from core import database
from core.llm import BudgetExceeded, LLMError, load_prompt
from core.causes import add_untestable, settle_verdicts
from core.consistency import cause_problems, fit_issues, gap_issues, missed_event, unexplained_note
from core.completeness import missing_parts
from core.provenance import check_findings
from core.unique_counts import CAPPED, KINDS, limit_confidence, unique_count_issues
from core.writing import finding_length_problems, finding_problems
from schemas.analysis import CHECKS, AnalysisPlan, AnalysisResult, PlanDraft, PlanStep, ProvenanceIssue
from schemas.context import DatasetContext
from tools.base import ToolResult, resolve_table, table_date
from tools.registry import TOOLS, result_for_ai, run_tool

SUBMIT = "submit_findings"


# ---------------------------------------------------------------------------
# What Claude is told about the data and the tools
# ---------------------------------------------------------------------------

def data_coverage(context: DatasetContext, db_path: Path | None) -> list[str]:
    """The first and last date in each table's time column, worked out by code, e.g. so 'November' means 2026-11."""
    lines = []
    with database.get_reader(db_path) as con:
        for t in context.tables:
            date_at = table_date(context, t.table)
            if date_at is None:
                continue
            where, column = date_at
            first, last = con.execute(f'SELECT MIN("{column}"), MAX("{column}") FROM {resolve_table(con, where)}').fetchone()
            by = f"{t.table} (dated by {where}.{column})" if where != t.table else f"{t.table}.{column}"
            lines.append(f"{by}: {first} to {last}")
    return lines


def context_as_text(context: DatasetContext, coverage: list[str]) -> str:
    """The semantic layer as compact text: what Claude needs, nothing more."""
    lines = [f"Business: {context.domain_summary}", "", "Tables:"]
    lines += [f"- {t.table}: {t.grain}. {t.description}" + (f" Time column: {t.time_column}." if t.time_column else "")
              for t in context.tables]
    lines += ["", "Metrics (use these names):"]
    lines += [f"- {m.name} ({m.unit}{', additive' if m.additive else ', not additive'}): {m.description}"
              for m in context.metrics]
    lines += ["", "Dimensions you can break down by:"]
    lines += [f"- {c.table}.{c.column}: {c.description}" for c in context.columns_with_role("dimension", "status")]
    dates = [c for c in context.columns_with_role("timestamp")]
    lines += ["", "Date columns:"]
    lines += [f"- {c.table}.{c.column}: {c.description}" for c in dates]
    lines += ["", "Measure columns:"]
    lines += [f"- {c.table}.{c.column}: {c.description}" for c in context.columns_with_role("measure")]
    if context.analysis_date:
        lines += ["", f"Every tool puts rows in months by {context.analysis_date} in this analysis (tables that can't be "
                  "linked to it use their own time column; each result says dated_by). Use the same date in run_sql."]
    lines += ["", f"Default time grain: {context.default_grain}", "Data covers:"]
    lines += [f"- {c}" for c in coverage]
    return "\n".join(lines)


def inline_refs(schema: dict) -> dict:
    """Pydantic puts nested models under $defs and points to them with $ref; write them out in place instead."""
    defs = schema.get("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items() if k not in ("$defs", "title")}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


def tool_definitions() -> list[dict]:
    """
    The tool list in the shape the Claude API expects: name, description and an
    input schema (built from each tool's Pydantic model). Always the same list in
    the same order, which matters for prompt caching: any change here would make
    the cached start of the conversation different.
    """
    tools = [{"name": t.name, "description": t.description, "input_schema": inline_refs(t.args_model.model_json_schema())}
             for t in TOOLS.values()]
    tools.append({
        "name": SUBMIT,
        "description": "Hand in your final answer and findings. Call it once, when you are done. Every number must "
                       "cite the id of the tool result it comes from.",
        "input_schema": inline_refs(AnalysisResult.model_json_schema()),
    })
    return tools


def tools_as_text() -> str:
    return "\n".join(f"- {t.name}: {t.description}" for t in TOOLS.values())


# ---------------------------------------------------------------------------
# Part 1: the plan (checkpoint 3)
# ---------------------------------------------------------------------------

def complete_plan(plan: AnalysisPlan, context: DatasetContext) -> None:
    """
    What code makes sure of in every plan, so nobody has to ask for it: a "why did it change" question always gets
    the scan for causes, and a date that doesn't exist is dropped. You can still remove the step at checkpoint 3.
    """
    if plan.date_column and plan.date_column not in context.date_columns():
        plan.date_column = ""
    if plan.question_type == "driver" and not any(s.tool == "find_causes" for s in plan.steps):
        first = next((n for n, s in enumerate(plan.steps, start=1) if s.tool == "compare_periods"), 0)
        plan.steps.insert(first, PlanStep(tool="find_causes", step=(
            "Search every group, unusual day and other metric for what could be behind the change, and measure how much "
            "the strongest one explains.")))


def propose_plan(question: str, context: DatasetContext, llm, model: str, db_path: Path | None = None,
                 feedback: str = "", logger=None) -> AnalysisPlan:
    """The key word of the question is settled first (agents/definition_agent.py). Then Claude turns your question into 3-6 steps for you to review, and for a "why" question lists causes to test."""
    coverage = data_coverage(context, db_path)
    definition = settle_definition(question, context, context_as_text(context, coverage), llm, model, db_path, feedback, logger)
    context = with_definition(context, definition)
    business = context_as_text(context, coverage)
    if settled := definition_text(definition, context):
        business += f"\n\n## How the key word is measured\n{settled}"
    prompt = (
        f"Question: {question}\n\n## Business context\n{business}"
        f"\n\n## Tools\n{tools_as_text()}"
    )
    if feedback:
        prompt += f"\n\nThe reviewer gave this feedback on an earlier plan. Follow it:\n{feedback}"
    draft = llm.ask(stage="analysis_plan", system=load_prompt("analysis_plan"), prompt=prompt, output_schema=PlanDraft, model=model)
    plan = AnalysisPlan(**draft.model_dump(), definition=definition)
    plan.analyst_notes, plan.possible_causes, plan.facts, plan.facts_problem = "", [], [], ""   # your box, and what is filled in below
    complete_plan(plan, context)
    if plan.question_type == "driver":
        propose_causes(plan, context, business, llm, model, db_path, feedback, logger)
    if logger:
        logger.log("plan_proposed", question=question, plan=plan.model_dump())
    return plan


def measure_again(plan: AnalysisPlan, context: DatasetContext, db_path: Path | None = None) -> None:
    """The facts about the change once more: you picked another definition, or the plan is used on new data. No AI."""
    with database.get_reader(db_path) as con:
        for way in plan.definition.ways:
            count_way(con, way, context)
    context = with_definition(context, plan.definition)
    if context.metric(plan.metric) is None and (plan.facts or plan.metric):   # its metric went with the old definition
        plan.metric, plan.part = context.question_metric, ""
    if plan.question_type == "driver":
        plan.facts, plan.facts_problem = measure_change(plan, context, db_path)


# ---------------------------------------------------------------------------
# Part 2: the agent loop
# ---------------------------------------------------------------------------

FREE_RETRIES = 4   # retries that only fix a table's headers and don't count as tool calls


@dataclass
class ToolCall:
    """One tool the agent ran: what it asked for and what came back."""

    call_id: str          # t1, t2, ... (what findings cite)
    name: str
    args: dict
    result: ToolResult
    reason: str = ""      # the text Claude wrote just before asking, if any


@dataclass
class AgentRun:
    """Everything one analysis produced. Like the working papers behind a memo."""

    question: str
    plan: AnalysisPlan
    model: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    result: AnalysisResult | None = None
    provenance: list[ProvenanceIssue] = field(default_factory=list)
    stopped: str = ""     # submitted | step_cap | budget | no_submit | turn_limit | error
    message: str = ""     # a plain-English note on how it ended
    turns: int = 0
    cost_usd: float = 0.0
    cap: int = 0          # This run's step cap (scales with the plan; Continue raises it)
    messages: list = field(default_factory=list)   # the whole conversation, kept so Continue can resume it
    system: str = ""
    draft: tuple[AnalysisResult, list[ProvenanceIssue]] | None = None   # findings sent back for a fix, kept in case the run stops
    reviews: list = field(default_factory=list)    # "Question this" checks (agents/review_agent.Review)

    @property
    def results_by_id(self) -> dict[str, ToolResult]:
        return {c.call_id: c.result for c in self.tool_calls}

    @property
    def used(self) -> int:
        """Tool calls that count against the cap. A few retries for a table's headers are free."""
        return len(self.tool_calls) - min(FREE_RETRIES, sum(c.result.free_retry for c in self.tool_calls))

    @property
    def unanswered(self) -> list[str]:
        """What the agent said it didn't get to (empty when it covered everything)."""
        return list(self.result.unanswered) if self.result is not None else []

    @property
    def can_continue(self) -> bool:
        """True if more tool calls could help: something is unanswered, or the run stopped at a limit."""
        return bool(self.unanswered) or self.stopped in ("step_cap", "turn_limit", "no_submit", "budget")


def analyst_items(plan: AnalysisPlan) -> list[str]:
    """The analyst's own instructions, one per line ('- ' bullets from the app)."""
    lines = [ln.strip().lstrip("-").strip() for ln in plan.analyst_notes.splitlines()]
    return [ln for ln in lines if ln]


def step_cap(plan: AnalysisPlan) -> int:
    """
    The step cap for this plan: about two tool calls per plan step and per analyst
    instruction, plus a few spare, between MIN_TOOL_CALLS and the MAX_TOOL_CALLS ceiling.
    Why scale it: a fixed cap of 10 gave a 3-step plan and a 9-item plan the same
    allowance, so the analyst's own extra steps were the ones left unanswered.
    """
    items = len(plan.steps) + len(analyst_items(plan))
    wanted = config.TOOL_CALLS_PER_ITEM * items + config.TOOL_CALLS_SPARE
    return min(config.MAX_TOOL_CALLS, max(config.MIN_TOOL_CALLS, wanted))


def estimate_continue_cost(run: AgentRun, extra: int) -> float:
    """Rough cost of `extra` more tool calls: the average cost per call so far in this run, times extra (+1 to submit)."""
    per_call = run.cost_usd / max(1, len(run.tool_calls))
    return per_call * (extra + 1)


def plan_as_text(plan: AnalysisPlan, context: DatasetContext | None = None) -> str:
    """The approved plan as text for Claude, including anything the analyst added."""
    text = f"Question type: {plan.question_type}\n\n" + "\n".join(
        f"{n}. {s.step} (tool: {s.tool or 'your choice'})" for n, s in enumerate(plan.steps, start=1))
    if context is not None and (settled := definition_text(plan.definition, context)):
        text += f"\n\nHow the key word is measured (approved, so use it everywhere):\n{settled}"
    if plan.checks:   # The statistical lens, chosen at the plan step and approved by the reviewer
        text += "\n\nStatistical checks to run (on the main change and the main driver only):\n" + "\n".join(
            f"- {c}: {CHECKS[c]}" for c in plan.checks)
    to_test = [(n, c) for n, c in enumerate(plan.possible_causes, start=1) if c.testable]
    if to_test:
        text += ("\n\nPossible causes to test. Give each one a verdict in `causes`, by its number, with the results that "
                 "show it:\n" + "\n".join(
                     f"{n}. {c.cause}" + (f" If true: {c.expect}" if c.expect else "") + (f" Test: {c.test}" if c.test else "")
                     + (f" Data: {', '.join(c.columns)}." if c.columns else "") for n, c in to_test))
    if plan.analyst_notes.strip():
        text += (
            "\n\nThe analyst added these instructions from their knowledge of the business. They take priority "
            "over the steps above: work through them FIRST, and say in your findings what you found for each one "
            "(or that the data can't show it):\n" + plan.analyst_notes.strip()
        )
    return text


def limit_notes(run: AgentRun, llm) -> list[str]:
    """Reminders added after tool results when the agent is close to a limit."""
    notes = []
    left = run.cap - run.used
    if left <= 0:
        notes.append(f"You have used all {run.cap} tool calls. Call submit_findings now with what you have, "
                     "and list anything you did not get to in unanswered.")
    elif left <= 2:
        notes.append(f"{left} tool call(s) left. Plan to call submit_findings soon.")
    if llm.budget_share_used >= config.BUDGET_WARN_SHARE:
        notes.append("This run's budget is nearly used. Call submit_findings now with what you have.")
    return notes


def run_analysis(
    question: str,
    plan: AnalysisPlan,
    context: DatasetContext,
    llm,
    model: str,
    db_path: Path | None = None,
    logger=None,
    on_event: Callable[[str, dict], None] | None = None,
) -> AgentRun:
    """
    Run the agent loop for one question and an approved plan. Never raises for
    limits: how the run ended is in run.stopped and run.message.

    on_event: optional function the app passes in to show progress live,
              called as on_event("tool", {...}) after each tool runs.
    """
    run = AgentRun(question=question, plan=plan, model=model, cap=step_cap(plan))
    # The start of every request, identical on every turn so it can be cached:
    # tools, then the system text (instructions + semantic layer).
    run.system = (load_prompt("analytics_agent") + "\n\n## Business context\n"
                  + context_as_text(context, data_coverage(context, db_path)))
    run.messages = [{"role": "user", "content": (
        f"Question: {question}\n\nApproved plan:\n{plan_as_text(plan, context)}\n\n"
        f"You may make at most {run.cap} tool calls, then call submit_findings."
    )}]
    if logger:
        logger.log("analysis_started", question=question, model=model, plan=plan.model_dump(),
                   max_tool_calls=run.cap, budget_usd=llm.budget_usd)
    return agent_loop(run, context, llm, db_path, logger, on_event)


def owed_results(messages: list, note: str) -> list[dict]:
    """
    The API needs an answer to every tool request in Claude's last message before
    the conversation can go on. When a run stopped (findings accepted, or a limit),
    those answers were never sent; this writes them.
    """
    last = messages[-1] if messages else None
    if not last or last["role"] != "assistant":
        return []
    blocks = [b for b in last["content"] if getattr(b, "type", None) == "tool_use"]
    return [{"type": "tool_result", "tool_use_id": b.id,
             "content": "Findings received." if b.name == SUBMIT else note} for b in blocks]


def continue_analysis(run: AgentRun, extra: int, context: DatasetContext, llm, db_path: Path | None = None,
                      logger=None, on_event: Callable[[str, dict], None] | None = None) -> AgentRun:
    """
    The reviewer clicked Continue: give the same conversation `extra` more tool calls.
    Claude still has every earlier result (t1, t2, ...), so nothing is re-run, and the
    new tool calls carry on numbering from there.
    """
    run.cap += extra
    todo = run.unanswered
    text = (f"The reviewer gave you {extra} more tool calls (up to {run.cap} in total). "
            + ("Cover what is still unanswered:\n" + "\n".join(f"- {t}" for t in todo) + "\n" if todo else
               "Finish the analysis. ")
            + "Then call submit_findings again with the COMPLETE set of findings: keep the earlier ones that still "
              "hold and add the new ones.")
    # Fixes the reviewer accepted since then are news to Claude: without this it would hand the old version back.
    fixed = [r for r in run.reviews if r.status == "accepted"]
    if fixed:
        text += ("\n\nThe reviewer questioned some findings and accepted these corrected versions. Use them, not your "
                 "earlier wording (ids like q1t1 are the checks that were run, and you may cite them):\n"
                 + "\n".join(r.after.model_dump_json() for r in fixed)
                 + f"\nThe answer now reads: {run.result.answer}\nThe data notes now read: {json.dumps(run.result.caveats)}")
    for r in run.reviews:
        if r.status == "proposed":
            r.status = "superseded"   # the findings are about to be rewritten, so this fix no longer fits
    owed = owed_results(run.messages, "Not run: the step cap was reached.")
    if run.messages and run.messages[-1]["role"] == "user" and isinstance(run.messages[-1]["content"], list):
        run.messages[-1]["content"].append({"type": "text", "text": text})   # never two user turns in a row
    else:
        run.messages.append({"role": "user", "content": owed + [{"type": "text", "text": text}]})
    run.stopped, run.message = "", ""
    if logger:
        logger.log("analysis_continued", extra_tool_calls=extra, cap=run.cap, unanswered=todo)
    return agent_loop(run, context, llm, db_path, logger, on_event)


def agent_loop(run: AgentRun, context: DatasetContext, llm, db_path, logger, on_event) -> AgentRun:
    """The loop itself, shared by a first run and by Continue."""
    cost_before = llm.total_cost_usd
    say = on_event or (lambda kind, info: None)
    log = logger.log if logger else (lambda *a, **k: None)
    tools = tool_definitions()
    messages = run.messages

    # One chance to fix each kind of problem. They are separate on purpose: a formatting slip must
    # not use up the chance to fix a number.
    fixes_left = {"format": 1, "numbers": 1, "writing": 1, "causes": 1, "missing": 1}
    run.draft = None
    nudges_left = 1          # one reminder if Claude stops without submitting
    refusal_turns_left = 1   # one turn of refused tool calls after the step cap, then we stop
    max_turns = run.turns + (run.cap - run.used) + 9

    while not run.stopped:
        if run.turns >= max_turns:
            run.stopped, run.message = "turn_limit", f"Stopped after {run.turns} turns without findings."
            break
        run.turns += 1
        try:
            response = llm.chat(stage="agent", system=run.system, messages=messages, tools=tools, model=run.model)
        except BudgetExceeded as e:
            run.stopped, run.message = "budget", str(e)
            break
        except LLMError as e:
            run.stopped, run.message = "error", str(e)
            break

        # Keep Claude's whole reply (text, thinking and tool requests) in the conversation.
        messages.append({"role": "assistant", "content": response.content})
        said = " ".join(b.text for b in response.content if b.type == "text").strip()
        requests = [b for b in response.content if b.type == "tool_use"]

        if not requests:
            if nudges_left:
                nudges_left -= 1
                messages.append({"role": "user", "content": "Please call submit_findings with your answer and findings."})
            else:
                run.stopped, run.message = "no_submit", "Claude stopped without handing in findings."
            continue

        replies = []
        refused = False
        for req in requests:
            if req.name == SUBMIT:
                reply = handle_submit(req, run, fixes_left, log, context, db_path)
                if run.stopped:
                    break  # accepted (or given up on): the loop ends
                replies.append(reply)
            elif run.used >= run.cap:
                refused = True
                replies.append({"type": "tool_result", "tool_use_id": req.id, "is_error": True,
                                "content": "Step cap reached: no more tool calls. Call submit_findings now."})
            else:
                replies.append(run_one_tool(req, said, run, context, db_path, logger, say))

        if refused and not run.stopped:
            if refusal_turns_left == 0:
                run.stopped = "step_cap"
                run.message = f"Stopped at the step cap ({run.cap} tool calls) without findings."
                messages.append({"role": "user", "content": replies})   # answered, so Continue can resume
                break
            refusal_turns_left -= 1

        if not run.stopped:
            # Send the results back (plus any limit reminders) and go round again.
            notes = [{"type": "text", "text": n} for n in limit_notes(run, llm)]
            messages.append({"role": "user", "content": replies + notes})

    if run.stopped != "submitted" and run.draft is not None:
        # The run stopped while Claude was still correcting its findings: show the last version, flagged.
        run.result, run.provenance = run.draft
        run.message += (" These are the last findings Claude handed in, before it finished correcting them. "
                        + check_message(run.provenance))
    run.cost_usd += llm.total_cost_usd - cost_before
    if run.stopped == "submitted" and run.unanswered:
        run.message += f" {len(run.unanswered)} item(s) of the plan were not answered; you can continue the analysis."
    log("analysis_finished", stopped=run.stopped, message=run.message, turns=run.turns,
        tool_calls=len(run.tool_calls), cap=run.cap, cost_usd=round(run.cost_usd, 5),
        unanswered=run.unanswered, provenance_issues=[i.model_dump() for i in run.provenance])
    return run


def run_one_tool(req, said: str, run: AgentRun, context, db_path, logger, say) -> dict:
    """Run one tool Claude asked for, record it as t1, t2, ... and return the trimmed result for Claude."""
    call_id = f"t{len(run.tool_calls) + 1}"
    started = time.perf_counter()
    args = dict(req.input)
    result = run_tool(req.name, args, context, db_path, logger, call_id=call_id)
    run.tool_calls.append(ToolCall(call_id=call_id, name=req.name, args=args, result=result, reason=said))
    say("tool", {"call_id": call_id, "name": req.name, "args": args, "error": result.error,
                 "seconds": round(time.perf_counter() - started, 2)})
    reply = {"type": "tool_result", "tool_use_id": req.id, "content": result_for_ai(call_id, result)}
    if result.error:
        reply["is_error"] = True  # tells Claude the call failed, so it can correct it
    return reply


def format_problems(e: ValidationError) -> str:
    """What didn't fit the required shape, in one line for Claude and the log."""
    return "; ".join(f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()[:10])


def writing_issues(result: AnalysisResult) -> list[ProvenanceIssue]:
    """House style problems (no "I", no "% of the change", no filler), in the same shape as the number problems."""
    return [ProvenanceIssue(finding=n, value="", evidence="", problem=f"Writing: {p}", severity="warning")
            for n, p in finding_problems(result)]


def number_issues(result: AnalysisResult, results: dict[str, ToolResult], context: DatasetContext,
                  db_path: Path | None) -> list[ProvenanceIssue]:
    """Every number problem: numbers that don't trace, and counts that may count something twice, and
    findings whose pieces don't fit together."""
    return (check_findings(result, results) + unique_count_issues(result, results, context, db_path)
            + fit_issues(result, results, context))


def length_issues(result: AnalysisResult) -> list[ProvenanceIssue]:
    """Texts over their word limit, in the same shape. Only used to ask Claude for a shorter version."""
    return [ProvenanceIssue(finding=n, value="", evidence="", problem=p, severity="warning")
            for n, p in finding_length_problems(result)]


def check_message(issues: list[ProvenanceIssue]) -> str:
    """One line on how the number check went."""
    if not issues:
        return "Every number was traced to a tool result."
    totals = sum(1 for i in issues if i.kind in KINDS)
    misfits = len({i.finding for i in issues if i.kind in CAPPED and i.kind not in KINDS})
    writing = sum(1 for i in issues if i.problem.startswith("Writing:"))
    errors = sum(1 for i in issues if i.severity == "error" and i.kind == "trace")
    unlisted = sum(1 for i in issues if i.kind == "trace") - errors - writing
    plural = lambda n, one, many: f"{n} {one if n == 1 else many}"
    parts = [
        errors and plural(errors, "number could not be found in the result it cites", "numbers could not be found in the results they cite"),
        unlisted and plural(unlisted, "number has no source listed", "numbers have no source listed"),
        totals and plural(totals, "count may include something twice", "counts may include something twice"),
        misfits and plural(misfits, "finding rests on pieces that don't fit together", "findings rest on pieces that don't fit together"),
        writing and plural(writing, "sentence breaks the writing style", "sentences break the writing style"),
    ]
    return "; ".join(p for p in parts if p) + ". Each one is flagged below."


def number_feedback(issues: list[ProvenanceIssue]) -> str:
    """The number problems, written so Claude can fix them."""
    listed = "\n".join(f"- {f'Finding {i.finding}' if i.finding else 'Answer or notes'}: {i.problem}" for i in issues)
    return ("Code checked every number against the cited tool results and found problems:\n" + listed +
            "\nFor each one: list it with the id of the tool result that contains it, or, if it is a simple "
            "calculation, list it with its calculation and inputs. Numbers in the answer or the data notes go in "
            "other_numbers. The hints are guesses by code: check them. If the number is wrong, correct it. If it "
            "is not a measurement (a time window, for example), write it in words. If you need a number no result "
            "contains, call a tool that returns it.\n"
            + ("A count of things can't be added up across groups that overlap. Run one query over all the groups "
               "with COUNT(DISTINCT id) and no split, and use that total; if a group count is of rows, say what the "
               "rows are (invoices, not accounts). If you have no tool calls left, leave the total out and say that "
               "the groups may overlap.\n" if any(i.kind in KINDS for i in issues) else "")
            + ("A finding whose parts, dates or reasons don't fit together can't be established. Fix what it rests on, or "
               "lower the claim.\n" if any(i.kind in CAPPED and i.kind not in KINDS for i in issues) else ""))


def writing_feedback(issues: list[ProvenanceIssue]) -> str:
    listed = "\n".join(f"- {'Answer or notes' if i.finding == 0 else f'Finding {i.finding}'}: {i.problem}" for i in issues)
    return "The writing breaks the house style, or says more than the data shows:\n" + listed + "\nRewrite those parts.\n"


def handle_submit(req, run: AgentRun, fixes_left: dict[str, int], log, context: DatasetContext,
                  db_path: Path | None) -> dict:
    """
    Check a submit_findings call. If the findings are accepted (with any
    remaining problems flagged for the reviewer), run.stopped is set and the
    loop ends. Otherwise returns the problems to send back to Claude, and uses
    up the chance for that kind of problem (fixes_left).
    """
    try:
        result = AnalysisResult.model_validate(req.input)
    except ValidationError as e:
        problems = format_problems(e)
        log("findings_rejected", reason="format", problems=problems)
        if fixes_left["format"] > 0:
            fixes_left["format"] -= 1
            return {"type": "tool_result", "tool_use_id": req.id, "is_error": True,
                    "content": f"The findings did not fit the required format: {problems}. Fix and submit again."}
        run.stopped, run.message = "error", f"Findings were not in the required format: {problems}"
        return {}

    issues = number_issues(result, run.results_by_id, context, db_path)
    writing = writing_issues(result) + gap_issues(result, context)
    too_long = length_issues(result)
    add_untestable(result, run.plan)
    causes = cause_problems(result, run.plan, run.results_by_id, context)
    missed, missed_note = missed_event(result, run.plan, run.results_by_id)
    unfinished = causes + [missed] * bool(missed)
    missing = missing_parts(result, run.plan, run.results_by_id, context)
    if (issues and fixes_left["numbers"] > 0) or (writing + too_long and fixes_left["writing"] > 0) or (
            unfinished and fixes_left["causes"] > 0) or (missing and fixes_left["missing"] > 0):
        log("findings_rejected", reason="provenance" if issues else "causes" if unfinished else "missing" if missing else "writing",
            causes=unfinished, missing=[m.problem for m in missing],
            issues=[i.model_dump() for i in issues + writing + too_long])
        content = ""
        if issues:
            fixes_left["numbers"] -= 1
            content += number_feedback(issues)
        if writing or too_long:
            fixes_left["writing"] -= 1
            content += writing_feedback(writing + too_long)
        if unfinished and fixes_left["causes"] > 0:
            fixes_left["causes"] -= 1
            run.cap = max(run.cap, run.used + 2)   # room to run what is missing
            content += ("The work on causes is not finished:\n" + "\n".join(f"- {c}" for c in unfinished) + "\nTest what is "
                        "missing, then give every possible cause a verdict in `causes`.\n")
        if missing and fixes_left["missing"] > 0:
            fixes_left["missing"] -= 1
            run.cap = max(run.cap, run.used + 2)
            content += "The answer leaves out something the reader needs:\n" + "\n".join(f"- {m.problem}" for m in missing) + "\n"
        run.draft = (result, issues + writing)
        return {"type": "tool_result", "tool_use_id": req.id, "is_error": True,
                "content": content + "Then call submit_findings again."}
    lowered = limit_confidence(result, issues)
    if lowered:
        log("confidence_lowered", findings=lowered, reason="a total was not confirmed, or the pieces don't fit together")
    corrected = settle_verdicts(result, run.plan, run.results_by_id, context)   # what a cause explains is looked up, not claimed
    if corrected:
        log("cause_verdicts_corrected", changed=corrected)
        causes = cause_problems(result, run.plan, run.results_by_id, context)
    result.unanswered += [c for c in causes if c not in result.unanswered]   # so Continue can finish them
    note = unexplained_note(run.results_by_id) if run.plan.question_type == "driver" else ""
    for text in reversed([definition_note(run.plan.definition), note, missed_note, *(m.note for m in missing)]):   # the first one ends up on top
        if text and text not in result.caveats:
            result.caveats.insert(0, text)
    issues += writing

    run.result, run.provenance, run.draft = result, issues, None
    run.stopped = "submitted"
    run.message = check_message(issues)
    log("findings_submitted", result=result.model_dump(), provenance_issues=[i.model_dump() for i in issues])
    return {}
