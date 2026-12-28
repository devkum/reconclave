"""
reports/builder.py: build the HTML report from the approved pieces. No AI here.

Everything in the report already exists and was checked or approved:

  - the title, summary and recommendations you approved at checkpoint 4,
    with every {n3} placeholder replaced by its traced number
  - the findings you kept, their numbers and which tool call each came from
  - the charts, drawn by code from the tool results
  - the KPI cards, the data quality scores and the cleaning steps you approved
  - the plan you approved, and an appendix with the SQL behind every result

The template (reports/templates/report.html.j2) is an HTML page with blanks,
and Jinja2 fills the blanks. Analogy: a Word mail-merge template, where the
data source is the run.

The file is self-contained (the chart library is inside it), so it opens
offline, can be emailed, and prints to PDF from the browser (Ctrl+P / Cmd+P).
"""

from datetime import datetime
from html import escape
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from agents.definition_agent import used_context
from agents.report_agent import ReportNumber, fill
from core.formatting import format_change, format_period, format_value, tidy_numbers, unit_from_label
from core.naming import learn, value_text
from core.writing import short, short_check
from dashboard.tables import finding_tables, humanize, tables_html
from dashboard.charts import build_figure, chart_rows, plotly_config, unit_for
from reports.style import BASE_CSS, font_css
from core.provenance import trace_all
from core.export_clean import left_alone
from core.unique_counts import KINDS
from schemas.report import ChartSpec, ReportDraft

TEMPLATES = Path(__file__).parent / "templates"
CONFIDENCE = {"established": "Established", "likely": "Likely", "not_established": "Not established"}


def chart_html(spec: ChartSpec, results: dict, context, first: bool) -> str:
    """A chart as an HTML snippet. The first chart carries the Plotly library; the rest reuse it."""
    result = results[spec.source]
    fig = build_figure(spec, result, unit_for(spec, result, context))
    if fig is None:  # a table spec: the finding's own table already shows these rows, so don't repeat them
        return ""
    # Bar charts are sized to their number of bars. That size becomes a maximum, so a chart never
    # grows wider than its card: it fills the card when the card is narrower.
    width = fig.layout.width
    fig.update_layout(width=None, autosize=True)
    html = fig.to_html(full_html=False, include_plotlyjs=True if first else False,
                       default_width="100%", config=plotly_config(spec.title, responsive=True))
    return f"<div style='max-width:{width}px'>{html}</div>" if width else html


CAUSE_WORDS = {"supported": "Supported", "minor": "Happened, but explains little", "not_measured": "Happened, effect not measured",
               "ruled_out": "Ruled out", "cant_tell": "Can't be tested with this data"}


def owner(c) -> str:
    """Whose percentage it is: 'Late', or 'SP, by its size' for a big group that moved like all the others."""
    return (value_text(c.measured_on) if c.measured_on != "unusual_days" else "unusual days") + (", by its size" if c.only_its_size else "")


def cause_rows(run) -> list[dict]:
    """The possible causes and what became of each, supported ones first."""
    order = list(CAUSE_WORDS)
    return [{"cause": c.cause, "verdict": CAUSE_WORDS[c.verdict],
             "explains": "" if c.explains_pct is None else
             f"{format_value(c.explains_pct, 'share')} ({owner(c)})",
             "reason": c.reason, "sources": ", ".join(c.evidence)}
            for c in sorted(run.result.causes, key=lambda c: (order.index(c.verdict), -(c.explains_pct or 0)))]


def build_report(state, draft: ReportDraft, numbers: list[ReportNumber], keep: list[int],
                 charts: dict[int, ChartSpec], path: Path | None = None, approved_by: str = "you",
                 cost_usd: float | None = None) -> Path:
    """Write runs/<run_id>/report.html (or path) and return where it is."""
    learn(used_context(state))
    run = state.analysis
    results = run.results_by_id
    failed = {(i.finding, str(i.value)): "may count something twice" if i.kind in KINDS else "not traced"
              for i in run.provenance if i.severity == "error" or i.kind in KINDS}

    findings, first_chart = [], True
    story = getattr(run, "story", None) or {}   # combined story mode: {finding: (role label, link sentence)}
    for n in keep:
        f = run.result.findings[n - 1]
        traces = trace_all(f.numbers, results)
        spec = charts.get(n)
        html = chart_html(spec, results, used_context(state), first_chart) if spec else ""
        if spec and "<div" in html:
            first_chart = False
        detail, settle = tidy_numbers(f.detail), tidy_numbers(f.next_check or "")
        # The card shows the point; anything beyond it waits under "More detail and sources".
        cut = [t for t, shown in ((detail, short(detail)), (settle, short_check(settle))) if t != shown]
        findings.append({
            "headline": f.headline, "detail": short(detail), "full_text": cut, "confidence": CONFIDENCE[f.confidence],
            "next_check": short_check(settle), "role": story.get(n, ("", ""))[0], "link": story.get(n, ("", ""))[1],
            "tables": [tables_html(finding_tables(f, results, used_context(state)))],
            "confidence_key": f.confidence, "chart": html, "chart_source": spec.source if spec else "",
            "numbers": [{"display": format_value(r.value, unit_from_label(r.label)), "label": r.label,
                         "evidence": r.evidence, "problem": failed.get((n, str(r.value)), ""),
                         "sources": ", ".join(r.sources), "how": t.how} for r, t in zip(f.numbers, traces)],
        })

    cited = {s for n in keep for r in run.result.findings[n - 1].numbers for s in r.sources}
    appendix = [{"id": c.call_id, "tool": c.name, "args": c.args, "sql": c.result.sql,
                 "cited": c.call_id in cited, "error": c.result.error} for c in run.tool_calls]

    applied = [s for s in state.steps if s.output_table]
    not_applied = [s for s in state.steps if not s.output_table]

    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=select_autoescape(["html", "j2"]))
    html = env.get_template("report.html.j2").render(
        fonts=font_css(), base_css=BASE_CSS,
        title=fill(draft.title, numbers),
        summary=fill(draft.executive_summary, numbers),
        takeaways=[fill(t, numbers) for t in draft.key_takeaways],
        recommendations=[fill(r, numbers) for r in draft.recommendations],
        question=run.question, run_id=state.run_id, model=run.model, approved_by=approved_by,
        generated=datetime.now().strftime("%d %b %Y, %H:%M"),
        kpis=[{"metric": humanize(k.metric), "value": k.texts[1], "previous": k.texts[0],
               "change": None if k.pct_change is None else format_change(k.pct_change, "percent"),
               "bad": k.bad, "period_a": format_period(k.period_a),
               "period_b": format_period(k.period_b)}
              for k in state.kpis],
        findings=findings, dropped=len(run.result.findings) - len(keep),
        caveats=run.result.caveats, not_established=run.result.not_established,
        next_questions=run.result.next_questions,
        dq={"before": state.dq_report.quality_score if state.dq_report else None,
            "after": state.after_report.quality_score if state.after_report else None,
            "issues": len(state.dq_report.issues) if state.dq_report else 0,
            "applied": [{"title": s.title, "table": s.table, "status": s.status, "rows_before": s.rows_before,
                         "rows_after": s.rows_after, "rows_changed": s.rows_changed} for s in applied],
            "not_applied": [{"title": s.title, "status": s.status} for s in not_applied],
            "left_alone": [x.removeprefix("- ").replace("`", "") for x in left_alone(state)]},
        causes=cause_rows(run),
        plan=[s.step for s in run.plan.steps], analyst_notes=run.plan.analyst_notes,
        tool_calls=len(run.tool_calls), cost=cost_usd, appendix=appendix,
    )
    path = path or state.logger.path.parent / "report.html"
    path.write_text(html, encoding="utf-8")
    return path
