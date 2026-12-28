# prompts/

The instructions each agent sends to Claude, as plain Markdown, so they can be read and edited without touching code. The agent fills in the live details (tables, columns, the plan) at run time.

| File | Used by |
|---|---|
| `semantic_layer.md` | Semantic agent |
| `data_quality.md` | Quality agent |
| `cleaning.md` | Cleaning agent |
| `definition.md`, `definition_choice.md` | Definition agent: the ways to measure a word, then the choice |
| `analysis_plan.md` | Planner |
| `plan_target.md` | Possible causes agent, when code can't measure what the plan names |
| `possible_causes.md` | Possible causes agent |
| `analytics_agent.md` | Analytics agent (the tool loop) |
| `review_finding.md` | Review agent ("Question this") |
| `viz.md` | Chart agent |
| `report.md` | Report agent |
| `story.md` | Storyline agent |
| `metric.md` | Metric helper |
| `ask_claude.md` | Ask Claude |
