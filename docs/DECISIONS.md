# Decisions

One short entry per design decision: what was chosen, what else was considered,
and why. Entries are grouped by theme; the numbers (D1 to D79) are the order the
decisions were made, and code comments refer to them.

## Contents

- [Foundations](#foundations): D1, D2, D3, D13, D9
- [Trust: no invented numbers, no unsafe SQL](#trust-no-invented-numbers-no-unsafe-sql): D4, D5, D12, D15, D47, D48, D20
- [The semantic layer and the AI's role](#the-semantic-layer-and-the-ais-role): D10, D29
- [Data quality and cleaning](#data-quality-and-cleaning): D6, D7, D49, D8, D11, D28, D36, D70
- [The analytics agent](#the-analytics-agent): D14, D27, D32
- [How the analysis thinks](#how-the-analysis-thinks): D31, D38, D34, D23, D46
- [Writing and tables people can read](#writing-and-tables-people-can-read): D33, D39, D40, D24
- [Human review](#human-review): D22, D30, D41, D43, D37
- [Outputs: report, deck, dashboard](#outputs-report-deck-dashboard): D19, D21, D25, D26, D42, D35, D44, D45
- [Evals: is the app right?](#evals-is-the-app-right): D71, D72
- [What the first round of the evals changed](#what-the-first-round-of-the-evals-changed): D73 to D79
- [Cost controls](#cost-controls): D16, D17, D18

---

## Foundations

### D1. Plain Python, no agent framework
- **Chose:** our own small modules and our own agent loop.
- **Considered:** LangChain, CrewAI, LangGraph, AutoGen.
- **Why:** when something breaks we debug our own 40 lines, not a framework.
  "I wrote the loop and the guardrails myself" is easier to explain and defend.

### D2. DuckDB as the database
- **Chose:** DuckDB, a database that lives in one file inside the project.
- **Considered:** SQLite (built for app records, slower for analytics), pandas only
  (no SQL to show, harder to guard), Postgres (needs a server).
- **Why:** fast GROUP BYs on millions of rows, reads CSVs directly, needs no
  server, and supports **read-only connections**, which is a safety layer.

### D3. Synthetic data with a planted cause
- **Chose:** a generator script (`data/generate_ecommerce.py`) with a fixed seed.
- **Considered:** a public Kaggle dataset.
- **Why:** we know the true answer (Pune Electronics volume fell, linked to slow
  delivery partner DP03), so we can *prove* the agent finds the real cause
  rather than a plausible story. `tests/test_generator.py` checks the story is
  still in the data.

### D13. Each run gets its own database file
- **Chose:** `runs/<run_id>/analytics.duckdb` next to that run's log.
- **Why:** uploading a new dataset can't mix with tables from an earlier one, and a
  run's data and log stay together for debugging.

### D9. One wrapper for every Claude call, with structured output
- **Chose:** `core/llm.py` is the only file that talks to Claude. It asks for a reply
  in a Pydantic shape (the API's structured output), retries once with the error if
  the reply doesn't fit, and logs tokens, cost and time for every call.
- **Considered:** calling the API directly inside each agent; asking for JSON in the
  prompt and parsing it ourselves.
- **Why:** retries, logging and error messages are written once. Structured output
  means the reply's shape is enforced by the API, and Pydantic checks it again.


## Trust: no invented numbers, no unsafe SQL

### D4. The SQL guard parses SQL instead of searching for words
- **Chose:** sqlglot turns the SQL into a tree; we inspect the tree.
- **Considered:** a list of banned words ("DROP", "DELETE").
- **Why:** word lists both over-block (a column called `dropoff_city`) and
  under-block (comments, odd spacing, functions like `read_csv`). The tree knows
  exactly which part is a statement, a table, a column, or a function.

### D5. Two ways into the database: read-only reader and gated writer
- **Chose:** all analysis uses a read-only connection. The only writer after
  loading is `write_clean_table`, which can only create `clean_*` tables from a
  guarded SELECT.
- **Why:** defence in depth. If the guard ever misses something, the database
  itself still refuses to change data. Raw tables are never modified, so
  "before vs after cleaning" is always available.

### D12. Tools take names, not SQL
- **Chose:** tools such as `breakdown_by(metric, dimension, period_a, period_b)` take
  names from the approved semantic layer and build the SQL themselves. Dimensions in
  another table are joined through an approved relationship, reduced to one row per
  key first so a join can never double count. Arithmetic (change, share of change,
  count vs average effect) happens in Python. `run_sql` is the escape hatch.
- **Why:** template SQL is written and tested once, so its numbers are consistent.
  The AI can only pick from names that exist, which removes a whole class of
  hallucinated columns.

### D15. Findings cite tool-call ids, and code checks every number
- **Chose:** each finding lists its numbers with the id of the tool result they came
  from. `core/provenance.py` checks each one appears in that result (allowing small
  rounding) and that numbers written in the text are listed. Problems go back to
  Claude once; anything still wrong is shown to you, flagged, never hidden.
- **Why:** "no number is invented" becomes something code enforces, not a hope.

### D47. Calculated numbers name their inputs, and each kind of problem has its own fix chance
- **Chose:** a number no tool returned may be listed with one simple calculation
  (difference, % change, share, ratio, sum) and its inputs. Code finds each input in its
  tool result, repeats the arithmetic and shows it under "Show sources" (107 - 193 = -86).
  The answer and the data notes are checked like the findings. Claude gets one chance to
  fix the format, one for the numbers and one for the writing. Counts must match exactly
  or be a true rounding. The log keeps the rows of every tool result.
- **Considered:** letting code search for any pair of numbers that gives the untraced one.
- **Why:** in a real run a formatting slip used up the only fix chance, so 11 correct
  numbers were shown as untraced. Searching for a match proves little, because among a
  dozen numbers some pair gives almost any percentage by luck; it is used only as a hint.
- **Limit:** the check proves where a number came from, not that the sentence describes it
  correctly ("total MRR fell 26%" when 26% is one segment). That is what D48 is for.

### D48. "Question this": Claude proposes a correction, code checks it, you decide
- **Chose:** a button on every finding. Code runs the analysis's queries again and stops if
  the data has changed. Claude then gets a fresh, short conversation with the finding, its
  sources and their SQL, up to 5 new queries, and must answer correct, wrong or can't tell.
  A correction must pass the same number check; you see before and after and accept or reject.
- **Considered:** letting Claude apply its own corrections; reusing the analysis conversation.
- **Why:** models tend to agree when challenged, so a silent fix could replace a right number
  with a wrong one. A fresh conversation is cheaper and isn't anchored on defending its work.

### D20. The report's words use placeholders, not numbers
- **Chose:** code builds a numbers list (traced finding numbers and KPI values, each
  with a key like n3). Claude writes "Revenue changed by {n3}"; code fills in the value
  and flags any unknown placeholder or any digit typed by hand. One retry, then
  remaining problems are shown at checkpoint 4.
- **Considered:** letting Claude write numbers and checking them afterwards.
- **Why:** the summary is new text, so it is where invented or mis-rounded numbers
  would slip in. A mail merge makes that impossible by construction, and the check
  catches the rare case where Claude (or the reviewer) types a digit anyway.


## The semantic layer and the AI's role

### D10. Code checks the AI's semantic layer before you see it
- **Chose:** every column, join, metric and date rule Claude proposes is tested
  against the real database. Metric SQL must pass the SQL guard and return one
  number. Join match rates are measured by code. If there are errors, Claude gets
  one retry with the exact error messages; then you review.
- **Why:** you review a proposal that is already known to run, and the time you
  spend goes on business meaning, not typos.

### D29. Claude helps define metrics and answer questions, but never edits
- **Chose:** a plain-English "add or edit a metric" box (Haiku proposes feasible /
  caveats / not possible plus the definition; code runs the guard, the semantic checks
  and a sample value; you add it) and a read-only "Ask Claude" box at each checkpoint.
  Info icons explain every term a reviewer judges.
- **Why:** metric definitions are business knowledge, so the analyst should be able to
  write them in words, while code still proves the SQL runs and is safe. Answers that
  can't change anything keep every decision with the human.


## Data quality and cleaning

### D6. Data quality checks are code, explanations are AI
- **Chose:** fixed checks in `core/dq_checks.py` count every problem.
  The AI only explains and ranks them.
- **Why:** counting has one right answer and must be repeatable. An AI might
  give a different count each time; code never does.

### D7. Checks are generic, business rules are inputs
- **Chose:** checks find what to test from column types and names (numbers,
  dates, columns ending in `_id`). Rules code can't guess (a delivery can't be
  before its order) are passed in as `DateOrderRule` objects.
- **Why:** the app must work for any industry. The semantic layer (AI plus
  your review) proposes these rules instead of us hard-coding them.

### D49. An id that repeats with a line number is not a duplicate
- **Chose:** before reporting duplicate ids, code looks for a whole-number column that runs
  1, 2, 3 within each id (at least 99% of ids, at least 10 repeated ones, never the same
  number twice). If there is one, the row's key is the pair, and nothing is reported.
- **Considered:** recognising names such as "sequential" or "line"; raising the 95% threshold.
- **Why:** in the public Olist data, 2,961 orders paid in several parts were reported as
  high-severity duplicates, and "exclude" would have deleted real payments. Values are safer
  evidence than names, and genuine duplicate ids are still found.

### D8. A simple, explainable quality score
- **Chose:** `100 x (1 - weighted bad cells / total cells)`, with weights
  high 1.0, medium 0.5, low 0.25.
- **Why:** anyone can recompute it by hand from the report. It is computed by
  code and shown with its breakdown, never estimated by the AI.
- **Limitation:** because it is per cell, a few hundred bad rows in a 50,000-row
  table still scores above 99. Read it alongside the issue list, not instead of it.

### D11. Cleaning steps read from {input} and keep the table's shape
- **Chose:** each step is one SELECT from the placeholder `{input}`, returning the
  same columns. Steps for a table chain: `orders -> clean_orders_s1 -> clean_orders_s2
  -> clean_orders`. Revert = mark the step reverted and rebuild everything from raw.
- **Considered:** UPDATE/DELETE statements on a copy; patching only the affected tables.
- **Why:** a SELECT can be checked by the same guard as any query, previewed without
  writing, and replayed in any order. Rebuilding from scratch can't leave a
  half-undone state, and takes about a second at this size.

### D28. Every quality issue gets an action you choose (amends D11)
- **Chose:** each check writes a row condition for the rows it counted (t."city" IS
  NULL). At checkpoint 2 you pick exclude / keep and flag / fill with a default / your
  own SQL / leave, and code writes the SQL, previews its impact and adds it as a step
  (u1, u2, ...) after Claude's steps. "Keep and flag" may add one true/false column
  named dq_flag_..., the one checked exception to D11's "same columns" rule.
- **Why:** issues Claude left alone had no button, so the only fix was editing raw files.
  Writing the SQL from the check's own condition means the action hits exactly the rows
  that were counted.

### D36. Claude recommends a fix per quality issue; you still decide (amends D28)
- **Chose:** the quality agent suggests leave / exclude / flag / fill with a reason; code
  keeps it only if that action makes sense for the issue; checkpoint 2 pre-selects it
  unless Claude's own cleaning step already covers the issue. A choice to leave it is
  remembered.
- **Why:** every issue defaulting to "Leave" made the reviewer do all the thinking.

### D70. Column types are guessed from the whole file
- **Chose:** loading reads every row of a CSV before it decides whether a column is a number, a date, yes/no or text.
- **Considered:** DuckDB's default, which reads about the first 20,000 rows.
- **Why:** a public hospital file has a medicine column that says "No" for 26,000 rows and then "Steady". It was taken
  for yes/no, and the load stopped with an error. Reading everything takes a moment longer on large files.


## The analytics agent

### D14. A hand-written agent loop with hard limits
- **Chose:** a plain `while` loop in `agents/analytics_agent.py`: Claude asks for a
  tool, code runs it through `run_tool()`, the result goes back with an id (t1, t2,
  ...), until Claude calls `submit_findings`. Limits: 10 tool calls, a budget cap,
  one reminder if Claude stops without submitting, one round to fix findings.
- **Considered:** the SDK's tool runner (writes the loop for you); an agent framework.
- **Why:** every rule we care about (step cap, budget, error feedback, provenance
  check before accepting findings) is a few visible lines in our own loop. Easier
  to explain and debug than hooks inside someone else's loop.

### D27. The step cap scales with the plan; Continue resumes the conversation
- **Chose:** cap = 2 x (plan steps + analyst instructions) + 3, between 6 and 30. The
  agent works through the analyst's instructions first, lists what it didn't reach in
  `unanswered`, and a Continue button adds 6 calls to the same conversation, with a cost
  estimate from the average cost per call so far.
- **Considered:** a bigger fixed cap.
- **Why:** the first live run hit the fixed 10-call cap with the analyst's own steps
  unanswered. The budget cap stays the real cost guard, and nothing is dropped silently.

### D32. Filters on every metric tool, so the agent can drill in
- **Chose:** compare_periods, breakdown_by, decompose_metric, trend and top_n take
  optional filters ({"city": "Pune"}); breakdown_by can also split each segment's change
  into volume and value. A dimension from another table is joined in the same safe way
  as the breakdown dimension.
- **Why:** "Pune fell" is a fact; "Pune orders handled by other partners held steady" is
  a cause. Without filters the agent fell back on run_sql or stitched numbers from
  separate comparisons, which read as guesswork.


## How the analysis thinks

### D31. Contributions in percentage points, not "share of the change"
- **Chose:** a breakdown gives each segment's change as points of the starting total
  (Pune -8.7M on 87.5M = -9.9 pts), plus "the total without the biggest mover"
  ("without Pune, revenue would have grown 4.2%"). The driver lines under tables are
  written by code in that language.
- **Considered:** share of the net change (the first approach).
- **Why:** shares go past 100% whenever segments move in opposite directions ("149% of
  the change"), which reads as a mistake. Points always add up to the headline % and are
  how finance teams talk. Devansh flagged it after the first live runs.

### D38. Every change is split into where the losses and the gains came from
- **Chose:** breakdown_by also returns each falling segment's share of all losses and
  each growing segment's share of all gains (each adds up to 100%), plus how much the
  gains made back. Every breakdown finding shows a "Where the losses came from" and a
  "Where the gains came from" table side by side (app, report, and their own deck
  slide). Effects on the total are shown as a plain % ("-9.9%"), never "pts". Breakdown
  tables get an "Other (n)" row so the visible rows add up to the Total. Code drops the
  sign after "fell"/"grew" so the report never says "fell -6.4%".
- **Why:** Devansh's review of the sample report: "of the cities that dropped, what is
  the percentage contribution of each to the total drop?" These are the first questions
  any manager asks, so they're built in instead of left to the agent. A pie only fits a
  losses-only or gains-only split; the deck uses tables and the waterfall.

### D34. The kind of question decides the framing
- **Chose:** the plan records a question type (driver, comparison, trend, snapshot),
  editable at checkpoint 3. It reaches the agent (which tools and lens to use), the
  chart defaults (a bridge for driver questions, a ranking for comparisons, a line with
  its turning point for trends) and the viz prompt.
- **Why:** one fixed formula made every answer look the same. Analysts pick the
  explanation to fit the question.

### D23. KPI cards compare the latest complete months
- **Chose:** up to four metrics from the semantic layer (totals first), last complete
  month vs the month before, computed by the same `compare_periods` tool.
- **Why:** a half month compared with a full month always looks like a collapse. Using
  the existing tool means KPI numbers are logged and carry their SQL like any other.

### D46. The statistical lens: checks that change confidence, not extra angles
Statistics answer "can we trust this?", so they are chosen at the plan step by question type (at most 3,
editable at checkpoint 3) and run on the main change and the main driver only, which avoids fishing for
chance "significant" results. A check changes a finding's confidence and wording; it becomes a finding of
its own only when it changes the answer (calendar or mix explains the change, the result disappears
without extreme values, a cohort retains far worse). 'Established' needs check_change to say the change is
beyond normal variation wherever it can be tested. The maths lives in core/stats.py (no new libraries;
the t distribution is written out and checked against Excel), SQL supplies only aggregates because the
guard caps rows at 1,000. Monthly data with one date per period is not tested; expected_range compares it
with earlier periods instead. Unusual values need two rules to agree (IQR 3x and robust z 3.5), with log
fences for lopsided positive columns so big-but-normal orders are not flagged.


## Writing and tables people can read

### D33. A house style checked by code
- **Chose:** prompts ask for conclusion first, third person, data notes instead of "I
  could not...". core/writing.py checks the findings and the report draft for first
  person, "% of the change" and filler phrases, and sends problems back once, in the same
  round as untraced numbers. What is left is shown as a warning; the reviewer decides.
- **Why:** prompts alone drift. A cheap code check makes the style a rule, the same way
  the provenance check makes "no invented numbers" a rule.

### D39. Names and periods written the way people write them
- **Chose:** one naming helper (core/naming.py) for every label in the app, report,
  deck, charts and dashboard: abbreviations stay in capitals (MRR, AOV, EMEA, Partner ID),
  from a built-in list plus any word the approved semantic layer writes in capitals.
  The style check flags "Mrr"/"mrr" in Claude's text. Weeks are written as the dates
  they cover ("5–11 Oct 2026"), never "w/c". A trend longer than six periods gets a
  summary table (start, peak, low, biggest move, latest) instead of a list; the chart
  shows every period.
- **Why:** Devansh's review: "w/c is weird and not intuitive", "MRR should be
  consistent", and a list of near-identical weekly numbers makes the reader do the maths.

### D40. Every table a person sees explains itself
- **Chose:** custom SQL must name its columns in words and carry a title (the tool refuses
  "n", "cnt", "win" and the like, and Claude retries); long results are pivoted into the
  usual comparison layout; a "chart" that only repeats the finding's own table is dropped;
  lowercase values are capitalised for display.
- **Why:** Devansh found a table with headers "win" and "n" shown twice. Readers should
  never need the SQL to read a table.

### D24. Findings tables are summaries; the audit trail is one click away
- **Chose:** each finding shows a small table built by code from the tool results it
  cites (Metric | Oct | Nov | Change | %, or the biggest segments), one-decimal
  percentages, and one driver line written by code ("92% of the drop came from fewer
  orders"). The list of numbers with their tool call ids moves into "Show sources".
- **Considered:** keeping the numbers list as the main table.
- **Why:** a reader wants the answer first and the proof on request. The table uses
  only tool-result numbers, so nothing new can be invented, and the proof is still there.


## Human review

### D22. Checkpoint 4: you sign off what goes to management
- **Chose:** before the report is built you can drop findings, choose each chart, edit
  the words (re-checked the same way as Claude's) or ask for a new draft with feedback.
  The decision, what was dropped and any open problems are logged.
- **Why:** the reviewer stays accountable for the conclusions, the same reason cleaning
  needs approval. Edits are flagged rather than blocked, because the human decides.

### D30. Going back: warn only where a change makes later steps stale
- **Chose:** finished steps are clickable in the sidebar; viewing is free. Approving a
  step again with no change moves on without redoing anything. A real change warns,
  names the later steps it clears (semantic layer → everything after; cleaning →
  findings and report, plan kept; plan → findings and report; findings → report), and
  only clears them after you say yes. Earlier choices are pre-filled; it is logged.
- **Why:** the same rule as a data pipeline: a change upstream makes downstream stale.
  The app never shows findings built on definitions that no longer exist, and looking
  never loses work.

### D41. Analyses are kept, not replaced
- **Chose:** a follow-up, a new question or a change to the plan or cleaning saves the
  current analysis with its report and deck (report_1, report_2 ...). A combined report
  and deck can be built from findings picked across analyses, with no new AI text.
- **Why:** people want the first report and the follow-ups, and to reuse charts across them.

### D43. Claude can propose the combined report's storyline; you approve it
- **Chose:** two ways to combine analyses: pick the order yourself, or let Claude propose
  a storyline (main question, one story or separate topics, order, a role and a lead-in
  per finding, what to leave out and why). Code checks the plan (every finding exists, used
  once, none missed, no typed numbers) with one retry; you edit and approve it before the
  report is built. Left-out findings appear as "Also checked" in the data notes. Separate
  topics become an Overview tab plus a tab per topic, and a divider slide per topic.
- **Why:** a combined report should read as one story, not stapled pages; but deciding
  what the story is stays with the reviewer, as at every other checkpoint.

### D37. A second demo dataset; no autonomous mode
- **Chose:** a SaaS subscription demo (accounts, MRR invoices, weekly usage, tickets)
  with its own planted story and quality issues, loaded through the unchanged pipeline.
  The planned Supervised/Autonomous toggle was dropped.
- **Why:** the SaaS demo proves the tool is domain-agnostic. Devansh's view on the
  toggle: an AI can't analyse well without the reviewer's context, so the checkpoints stay.


## Outputs: report, deck, dashboard

### D19. Claude picks charts; code checks and draws them
- **Chose:** Claude returns a `ChartSpec` per finding (chart type, which tool result,
  which columns). `dashboard/charts.py` checks it against the real result (does the
  result exist, does the finding cite it, are the columns real and numeric) and draws
  it with Plotly from that result's rows. A failed pick falls back to code's default
  chart for that kind of result.
- **Considered:** letting Claude write Plotly code; code-only charts.
- **Why:** generated code would have to be executed and could plot numbers that never
  came from a query. Code-only charts work, but don't know the point of the finding;
  Claude's pick and headline-style title do.

### D21. A self-contained HTML report, PDF via the browser
- **Chose:** a Jinja2 template filled by code, with the Plotly library inside the file
  (about 5 MB), so it opens offline and can be emailed. Ctrl+P / Cmd+P saves a PDF.
- **Considered:** ReportLab or WeasyPrint PDFs; loading Plotly from the internet (CDN).
- **Why:** PDF libraries are fiddly and lose the interactive charts. A CDN link makes
  the file small, but the charts vanish without internet access.

### D25. Exports are built by code from what was approved
- **Chose:** Export to PowerPoint (python-pptx) and an offline dashboard HTML file,
  both built from the approved findings, charts and semantic layer, with no AI call.
  Slide charts are native PowerPoint charts drawn from the same tool-result rows.
  Per-chart PNGs come from the chart toolbar's camera icon (scale 2, named after the chart).
- **Considered:** chart images rendered on the server (kaleido); a hosted dashboard.
- **Why:** server-side images need a headless Chrome installed, which is fragile on a
  laptop; native charts stay editable and carry their data. A file needs no server or
  accounts and still uses only approved definitions.

### D26. The dashboard adds up a pre-computed cube
- **Chose:** code pre-aggregates each metric per month x (up to 3) dimension values,
  folding all but the top 8 values into "Other", and the page only adds those totals up.
  AVG(x) metrics are stored as SUM(x) and COUNT(x); other non-additive metrics (distinct
  counts, ratios) are shown for the whole data only, and the page says so.
- **Why:** filtering needs a database or a summary. Sums and counts add up exactly; a
  distinct count does not (one customer in two cities), so it is never filtered rather
  than shown wrong.

### D42. The dashboard is a multi-page report, and the app shares the house style
- **Chose:** one dashboard tab per table with metrics over time, an Overview and a Data
  quality tab; code-written takeaway lines; a month picker. The Streamlit app gets the same
  palette and font through its theme file, plus a little CSS on stable hooks only.
- **Why:** a single page of bare charts didn't say anything; heavy CSS would break on
  Streamlit updates.

### D35. One visual system for app, report, dashboard and deck
- **Chose:** a muted palette (navy for totals, slate grey for context, one highlight
  colour for the thing that matters), charts sized to their number of bars, months as
  "Oct 2026", bridges from the old total to the new one, no pies. The PowerPoint export
  was rebuilt as a business deck: action titles, one message per slide, an executive
  summary with three takeaways, next steps and an appendix.
- **Why:** Devansh judged the first deck "poorly generated". Consistency and one clear
  highlight are what make output look professional rather than automatic.

### D44. The deck follows the reviewer's case-study style
- **Chose:** Space Grotesk titles and Inter text, one size scale, warm paper background,
  navy and one orange, small orange labels over titles, white and dark cards. Text heights
  are estimated so blocks never overlap; positions are whole EMUs.
- **Why:** the first deck had overlaps, a table off the margin and inconsistent sizes.

### D45. One look for the deck, the HTML report and the dashboard
The HTML report, the combined report and the dashboard now use the deck's design: paper background,
navy, one orange highlight, Space Grotesk headings and Inter text. The fonts are embedded in each file
(about 115 KB, SIL Open Font License) so pages look the same offline or printed. Charts in the app,
report and dashboard share one palette (dashboard/charts.py). Bar charts keep their bar-count width
as a maximum, so they shrink to fit a narrower card instead of spilling out of it.

### D50. Word limits that code enforces
- **Chose:** every part of a report has a word limit in one list (`LIMITS` in core/writing.py): headline 20,
  "What it means" 40, "In brief" 45 and so on. The prompts ask for less, code counts, and anything over goes
  back to Claude once, corrections from "Question this" included. If a text is still too long, the report and
  the deck keep its first whole sentences; the full finding stays under "More detail and sources" and in the
  speaker notes. The Report page shows each finding as the report will.
- **Considered:** only asking for short text in the prompt; cutting at a fixed number of characters.
- **Why:** "3 to 5 sentences" was being followed with sentences of 40 words, so real summaries reached 144
  words. Whole sentences are kept, and never cut at "but", so a caveat is not turned into a claim.

### D51. Count again before trusting a total
- **Chose:** when a number adds up counts of accounts, customers, orders and so on, or calls a row count
  "accounts", code asks the data for the number of different ids behind it (core/unique_counts.py). For
  Claude's own SQL it reruns the query for the same groups without the split; for the metric tools it
  recalculates the metric over all the groups at once. A difference, or a total that can't be recounted, goes
  back to Claude once. What is left is shown, and the finding can't be "established".
- **Considered:** only telling Claude the rule (done as well); a stronger model; blocking every added-up count.
- **Why:** a real run said 202 accounts, "established", because 197 + 3 + 2 was correct arithmetic. Two
  accounts had both a paid invoice and a refund row, so there were 200. The number check proves the source and
  the sum, not that the groups can be added.
- **Limit:** it relies on the number's label and the id columns in the semantic layer, and it can't tell that a
  query selected the wrong accounts.

### D52. Headers are written for people, not taken from the query
- **Chose:** Claude gives each column of its own query a short header, separate from the column name. Code fixes
  small slips (months, "amt"), and sends back headers over 5 words, code words and duplicates (core/headers.py).
  A one-row result is printed as one line per number, under the table's title. Share and Total appear only when
  code finds that the parts add up to the total; parts that are zero are left out of that table.
- **Considered:** only tidying column names; asking for better names in the prompt.
- **Why:** a real slide had the headers "Accounts paid oct not paid nov" and "With no nov invoice" over one wide
  row. A good column name says everything; a good header says only what the title doesn't.
- **Limit:** code checks the form of a header, not whether it describes the column correctly.

### D53. One date for the whole analysis
- **Chose:** the analysis plan names one date, taken from the question ("by purchase date") and editable at
  checkpoint 3. Every tool uses it, also when it sits in another table, and joins can pass through a middle table
  (reviews to orders to customers). Results show which date they used.
- **Considered:** each metric keeping its own date; asking for the right date in the prompt.
- **Why:** in a real run the total used the review date (-0.07) and the split by state used the purchase date
  (-0.21). Both numbers were traced, and together they told a wrong story.

### D54. The parts of a finding must fit together
- **Chose:** code compares the pieces a finding cites with the total change it explains, and the dates behind them
  (core/consistency.py). A mismatch goes back to Claude; if it stays, the finding can't be "Established".
- **Why:** tracing proves each number, not that the numbers belong together. "Rio more than explains the drop"
  should have stopped the finding by itself.

### D55. "Why" questions: Claude suggests causes, code scans for the rest
- **Chose:** Claude writes a list of possible causes for each question, editable at checkpoint 3, and gives each a
  verdict (see D57). Separately, find_causes needs no list: it recalculates the change
  without each approved group, finds unusual days, and shows which other metrics moved more than they usually do.
  Groups are ranked by how much they explain beyond their size, so the biggest segment doesn't win by default.
  If the best group explains under half, code writes that in the data notes. Claude may also propose helper
  columns at checkpoint 1 (such as "Late" or "On time") so a cause hidden in two dates becomes a group.
- **Considered:** fixed instructions per kind of data (check late deliveries, check daily spikes).
- **Why:** a fixed list always misses the next case and has to be written again for every business.
- **Limit:** it can only find causes that are in the data, and leaving a group out shows a link, not proof.
  Black Friday is Claude's knowledge; the data only shows an unusual day.

### D57. A cause has to earn its verdict
- **Chose:** Claude writes the list in its own call, after code has measured the plain facts (size, usual move,
  unusual days, what else moved) but not which groups explain the change: a list written after seeing the answer
  only repeats it. At most five causes, each with what the data would show if it were true and the columns its
  test needs. Code checks those columns, moves a cause without data to "Can't be tested" and drops tests that
  only count the same number by another date (core/causes.py). "Supported" needs a measured share of the change,
  at least a quarter. D64 has the full rule.
- **Considered:** judging the wording of a cause with more instructions; asking for exactly five.
- **Why:** something can have happened and still not be the reason. A quota invites filler.
- **Limit:** the threshold is a judgement, and explained shares of different causes overlap.

### D58. Averages are ranked by their effect on the overall value
- **Chose:** a breakdown of an average gives each group its effect on the overall value (its size and its own
  change together). Those effects add up, so they rank the groups and make the bridge chart. A bridge of anything
  that doesn't add up is refused.
- **Why:** ranked by its own fall, a state with 23 reviews led the table, and a bridge of 27 such falls showed a
  score dropping by 8 on a scale of 5.

### D59. No capping of values that may be real
- **Chose:** code replaces a "cap" suggestion with "leave" when Claude calls the values genuine or when a metric
  adds the column up. The reviewer can still choose it.
- **Why:** capping lowers real totals. The outlier check answers the same question without changing the data.

### D56. The cleaning page: an overview first, details on demand
- **Chose:** a table of every issue on top, with what Claude suggests and the issues that need a decision first.
  Below it, two folded groups: issues that need a decision, and issues to leave alone. Each issue has its name, the
  reason and your action. Steps name the issues they fix.
- **Considered:** every decision open on the page; steps referring to "Issue 9".
- **Why:** nobody remembers an issue by its number, and 19 of 23 issues in a real run needed no decision.

### D60. The same data gives the same numbers
- **Chose:** when a cleaning step keeps one row per id, code adds the other columns to the end of its sort
  (core/ties.py), in the SQL the reviewer sees. Lookups through a repeated key also take a fixed value.
- **Why:** Olist has repeated review ids with the same timestamp. The database kept either one, so two runs gave
  78.1% and 78.4% for the same question.
- **Limit:** which of the tied rows is right is unknown. The rule only makes the choice repeatable.

### D61. Claude's own queries read the cleaned data and count each thing once
- **Chose:** code points a query at the cleaned tables, whatever name Claude writes, and refuses one whose join
  repeats the rows it counts or averages (core/query_checks.py). The message says how to fix it, and the retry
  doesn't use up a tool call.
- **Considered:** telling Claude to do both in the instructions.
- **Why:** a query on the raw tables ignores the approved cleaning. A join from orders to items counted 970 late
  orders where there were 861.

### D62. A split on the many side puts each row in one group
- **Chose:** a review of an order with sellers in two states goes to the group "(several)". With one state, it
  goes to that state. Every row is counted once, so the groups add up to the total.
- **Considered:** refusing such splits; counting the review under each seller.
- **Why:** refused, seller state and product category could only be judged by guesswork or by queries that count twice.
- **Limit:** a split where most rows have several values says little, so the cause scan leaves it out.

### D63. Some claims without a number are checked too
- **Chose:** code looks up two kinds of sentence (core/claims.py): that a group "fell most", and that something
  is "not in the data". The first is compared with each group's own change, for groups with at least 30 rows. A
  wrong one goes back once; if it stays, the finding is flagged and can't be "Established", and a chart falls back
  to a plain title.
- **Why:** Rio de Janeiro pulled Olist's score down most because it is large, but other states fell further.
  Every number in that sentence was right.
- **Limit:** it knows common phrasings only. A claim worded in another way passes.

### D64. One rule turns a measured share into a verdict
- **Chose:** under 10% of the change is "Ruled out", 10 to 25% "Happened, but explains little". From 25% it can be
  "Supported", if Claude says so: code lowers a verdict and never raises one. A group that explains no more than
  its own size is ruled out, whatever its share. When Claude names no group, code uses the strongest group of the split the cause is about.
- **Why:** the same measurement was called ruled out, explains little and not measured in three runs. São Paulo's
  sellers "explain" 44% of the drop only because they hold most of the orders; their scores fell like everyone's.
  Charts and tables of the scan leave such groups out too.
  The table names the group behind each percentage. When Claude tested a cause only with a query of its own, code
  gives it no percentage: São Paulo's share says nothing about "new sellers scored lower".
  A live run showed why code must not raise one: the Black Friday days explain 32% of the drop, and that turned
  "first-time buyers rated lower" into "Supported", although 97% of buyers were first-time in October too.
- **Limit:** the lines are a judgement. From 25% up, or without a measured share, runs can still differ.

### D65. An event is looked for on every date of a record
- **Chose:** find_causes and the facts before the list of causes also look at the other dates of the same records
  (delivered, due, handed over), one half of the compared time further, for stretches of at least three unusual days.
  A cause whose test needs such a date can't be ruled out by a query that never looked at it.
- **Considered:** telling Claude about strikes and public holidays; scanning by purchase date only.
- **Why:** a truckers' strike began on 21 May 2018. By purchase date, the orders placed after it were the least late,
  so a live run ruled the strike out. By delivery date it is plain: 490 deliveries in a week instead of 1,790, and
  most of May's late orders were on the way at that moment.
- **Limit:** a quiet stretch shows that something happened, not what. Whatever takes long always straddles a date, so
  the earlier period is cut at the same day for comparison.

### D68. Code tests an event, and its answer can't be left out
- **Chose:** find_causes splits both periods' rows by where they stood when the event began (finished, under way, not
  yet started) and compares the share that went wrong. When that accounts for at least half of the change, a cause that
  needs the event's date can't be ruled out, and findings that never mention it go back once. If it is still missing,
  code writes the data note.
- **Considered:** describing the right test in the instructions only.
- **Why:** with the instructions alone, a live run listed the strike first and still ruled it out: it counted the late
  orders that arrived up to 31 May. Held-up parcels arrive after that, 406 of May's 443 late orders in June or later.
  The split by stage is plain: 21.7% of the orders under way on 25 May came late, against 9.3% a month earlier, and the
  other stages did not get worse. In November 2017 the same test explains 23% at most, so it doesn't fire on every sale.

### D69. A change that can't be measured is corrected or said, never skipped
- **Chose:** a plan names the metric and, apart from it, the part it is about ("delivery result = Late" of the order
  count). When code can't measure what the plan names, Claude gets the reason and corrects the metric, the part or the
  periods once. If that fails too, checkpoint 3 says that the list of causes was written without facts, and why.
- **Considered:** guessing the closest metric name in code; stopping the plan.
- **Why:** a live plan named "late orders", which is a part of a metric and not a metric. The facts were skipped, only
  the log said so, and the list of causes looked as well informed as any other.
- **Limit:** one part, with one value. The correction is one more small call, only when it is needed.

### D66. A part of a count is shown next to its whole
- **Chose:** with a filter, a count or total also gives its share of all rows, per group too. When most tool calls are
  about one part of a metric ("late orders"), that part and its share lead the number cards.
- **Why:** 443 late orders against 306 can mean more orders or worse deliveries. Only the share (4.4% to 6.5%) tells.

### D67. Stray records at the edge of the data are not a month
- **Chose:** the dashboard and the number cards skip months at either end that hold under a tenth of a usual month's
  rows. The dashboard opens on the last month that every subject area has in full.
- **Considered:** dropping only the very last month.
- **Why:** Olist stops in August 2018 but has 16 orders in September and 4 in October, so the dashboard opened on a
  fall of 99.9%. A thin month in the middle stays, because there it is news.


## Evals: is the app right?

### D71. An exam with known answers, on questions the app was never tuned for
- **Chose:** 8 questions from 5 fields, asked twice each. Five are fresh and three are practice (we fixed the app because
  of them), scored apart. Three of the fresh ones have no story to find: a fall that never
  happened, a cost the data doesn't hold, and a difference that is only chance.
- **Considered:** more questions; more runs; an eval service such as LangSmith.
- **Why:** fixing one live question at a time improves that question, not the app. An app that always finds a cause can
  look clever and still be wrong. Plain Python is enough for 16 runs, and every step can be read.
- **Limit:** 16 runs give a rough score. One question more or less between rounds can be luck.

### D72. Code marks the numbers, a second Claude the words, and a person decides
- **Chose:** code looks for the key figures. A second Claude answers small yes/no questions and must quote the sentence it
  went by; code checks that the quote is in the answer. Marks given by hand replace both.
- **Considered:** asking for one overall grade from 1 to 10.
- **Why:** a small question with a quote can be checked, a grade can't. The marker is the same model as the app, so it may
  miss the same mistakes. The scorecard therefore says how often it agreed with the person.


## What the first round of the evals changed

Each of these came from an answer that failed or misled on questions the app had never seen. None is written for one
dataset, and the question that led to it is now practice, not part of the fresh score.

### D73. Only a real id is counted once
- **Chose:** the double-count check (D51) trusts a column as an id when its name says so (id, key, code), when another
  table links to it, or when it hardly ever repeats. Otherwise the rows are counted and nothing is "corrected".
- **Considered:** believing the role Claude gives each column.
- **Why:** a flight number leaves every day. The check called 1,261 cancelled flights wrong, because there are only 824
  different flight numbers, and a right answer was sent back.
- **Limit:** a single table with several rows per "order_number" is no longer caught.

### D74. One time zone, the data's own
- **Chose:** a time that carries a zone is turned into a plain time once, at loading. If the table has its own year, month
  and day columns, the zone is the one in which both agree; otherwise it is UTC. The profile page says which.
- **Considered:** UTC for every file.
- **Why:** the database showed such times in the zone of the computer. On a laptop in India the busiest day had 738
  cancelled flights; the truth is 472 and 393 on two days. UTC alone would still move New York evenings to the next day.

### D75. The answer is checked for what it leaves out
- **Chose:** code sends an answer back once when it gives a % without the numbers before and after, names only some of the
  days behind a change, doesn't test a gap between groups, or explains a sudden slowdown everywhere without saying that it likely
  came from outside the business (core/completeness.py). What stays out is added as a data note.
- **Considered:** only asking for it in the prompt.
- **Why:** all numbers in those answers were right. The checks so far looked for what is wrong, not for what is missing.
- **Limit:** the word for an outside event comes from a fixed list, so a rare word for one is asked for again.

### D76. A word that is no column is defined before the plan
- **Chose:** a small step before the plan (agents/definition_agent.py). Claude gives two or three ways to measure the word and who each one
  would count by mistake, code counts them, Claude picks one, and you can change it at checkpoint 3. The choice becomes a
  metric for that one analysis, and the data notes state it.
- **Considered:** asking for more metrics in the semantic layer; asking the user every time.
- **Why:** asked who cancels most, the app compared failed payments, the nearest metric it had. A failed payment is not a
  cancellation. The semantic layer is written before anyone asks a question, so it can't foresee every word.
- **Limit:** one word per question, and one or two more small calls.

### D77. One test for a gap between groups
- **Chose:** check_groups: a chi-square test for rates, Welch's ANOVA for averages, over all groups at once.
- **Considered:** comparing the highest group with the lowest.
- **Why:** the existing tests only compared periods. With enough groups, one always comes out worst, so comparing the two
  extremes finds a "worst channel" in pure chance.

### D78. Unusual days are ranked by how many rows they add
- **Chose:** the three days with the most extra (or missing) rows. A day with at least 30 is judged even when the usual level is almost zero.
- **Considered:** ranking by "times the usual level", as before.
- **Why:** 393 cancellations on a Saturday were skipped, because a usual Saturday has 3, and a day with 73 was listed instead.

### D79. An approved plan can be used again
- **Chose:** what you approve at checkpoints 1 and 3 is kept on your computer per dataset layout, and offered the next time
  you load the same kind of files. The numbers are always measured again. Automatic approvals (the evals) are not kept.
- **Considered:** a temperature of 0, which this model doesn't accept and which would not guarantee the same text anyway.
- **Why:** Claude's plan differs a little from run to run. For a number reported every month, how it is counted should not.


## Cost controls

### D16. Prompt caching only where the same prompt is re-sent
- **Chose:** automatic caching (`cache_control` on the request) in the agent loop
  only. Tools and system text are identical on every turn, and the conversation only
  grows at the end, so each turn reads the earlier turns from the cache.
- **Considered:** caching every call.
- **Why:** a cache write costs 25% more than normal input. The one-shot steps send a
  different prompt each time, so caching them would add cost and save nothing.

### D17. Claude reads a trimmed copy of each tool result
- **Chose:** `result_for_ai()` sends at most 20 rows and about 6,000 characters,
  without the SQL. The full result is kept for the app, the log and the provenance check.
- **Why:** every result stays in the conversation and is re-sent on each later turn,
  so an oversized result is paid for many times over.

### D18. A per-run budget cap and a model switch
- **Chose:** every Claude call checks the run's spend first (default cap $1.00,
  editable in the sidebar); the agent is told to wrap up at 80% and stopped at 100%.
  The plan and the agent loop run on Haiku 5.5 (the default) or Sonnet 5.5, picked in the sidebar.
  Sonnet requests ask for the API's automatic fallback model if Sonnet declines.
- **Why:** a looping agent or a bug can never run up a large bill. Haiku is about
  20x cheaper for building and testing; Sonnet reasons better for the real demo.
